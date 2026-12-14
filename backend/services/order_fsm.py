"""
Phase 1B: deterministic order/appointment finite state machine.

States : BROWSING -> COLLECTING_ITEMS -> COLLECTING_DETAILS -> AWAITING_CONFIRM -> COMMITTED
         (COMMITTED resets to BROWSING-equivalent when the caller starts a new order)

The LLM only ever *proposes* tool calls. Every transition, price and total is computed here in
Python from the cached verified catalog (`AgentCatalogSnapshot`) via `entity_resolver`; nothing the
model says about prices is trusted. `commit_order` is blocked in Python unless every precondition holds.

Draft persistence is dual-backed: Redis (Upstash, key `voxera:draft:{agent_id}:{session_id}`, TTL 1800s)
plus a bounded process-local LRU/TTL mirror (max 500 sessions). RAM is read first, so a Redis outage or
eviction mid-call never loses the caller's order.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from collections import OrderedDict
from dataclasses import asdict, dataclass, field, fields as dc_fields
from decimal import Decimal, InvalidOperation
from typing import Any, Awaitable, Callable, Dict, Iterable, List, Optional, Set, Tuple

from rapidfuzz import fuzz

from backend.config import settings
from backend.services import knowledge_rag, llm_router
from backend.services.catalog_cache import AgentCatalogSnapshot, CatalogItemSnapshot
from backend.services.entity_resolver import (
    ResolutionStatus,
    compute_verified_draft,
    normalize_mention,
    resolve_item_mention,
)

logger = logging.getLogger("voxera.order_fsm")

DRAFT_TTL_SECONDS = 1800
MAX_LOCAL_DRAFTS = 500
MAX_TOOL_HOPS = 2  # max LLM calls (with tool execution in between) per voice turn
MAX_QTY_PER_LINE = 50
REMOVE_MATCH_MIN_SCORE = 70
SLOT_MATCH_MIN_SCORE = 70
SLOT_AMBIGUITY_MARGIN = 3
_CENTS = Decimal("0.01")


class FSMState:
    BROWSING = "BROWSING"
    COLLECTING_ITEMS = "COLLECTING_ITEMS"
    COLLECTING_DETAILS = "COLLECTING_DETAILS"
    AWAITING_CONFIRM = "AWAITING_CONFIRM"
    COMMITTED = "COMMITTED"
    ALL = (BROWSING, COLLECTING_ITEMS, COLLECTING_DETAILS, AWAITING_CONFIRM, COMMITTED)


def fmt_money(value: Any) -> str:
    d = Decimal(str(value)).quantize(_CENTS)
    return str(int(d)) if d == d.to_integral_value() else f"{d:.2f}"


# ----------------------------------------------------------------------------
# Draft model
# ----------------------------------------------------------------------------


@dataclass
class LineItem:
    item_id: str
    name: str
    qty: int
    unit_price: str  # Decimal as string (verified, never from the LLM)
    variant_label: Optional[str] = None
    confidence: float = 1.0

    @property
    def line_total(self) -> Decimal:
        return (Decimal(self.unit_price) * self.qty).quantize(_CENTS)


@dataclass
class SessionDraft:
    agent_id: str
    session_id: str
    state: str = FSMState.BROWSING
    items: List[LineItem] = field(default_factory=list)
    clarification_attempts: Dict[str, int] = field(default_factory=dict)
    slot_id: Optional[str] = None
    slot_label: Optional[str] = None
    customer_name: str = ""
    customer_phone: str = ""
    confirmation_prompted: bool = False
    readback_pending: bool = False  # a read-back of the verified total is owed to the caller
    last_committed_order_code: Optional[str] = None
    commit_seq: int = 0  # number of orders already committed in this session (part of the idempotency key)
    turn_count: int = 0
    updated_at: float = field(default_factory=time.time)

    @property
    def verified_total(self) -> Decimal:
        return sum((i.line_total for i in self.items), Decimal("0.00")).quantize(_CENTS)

    def has_content(self) -> bool:
        return bool(self.items) or bool(self.slot_id)

    def to_json(self) -> str:
        return json.dumps(asdict(self), ensure_ascii=False)

    @classmethod
    def from_json(cls, raw: str) -> "SessionDraft":
        data = json.loads(raw)
        known = {f.name for f in dc_fields(cls)}
        kwargs = {k: v for k, v in data.items() if k in known and k != "items"}
        line_fields = {f.name for f in dc_fields(LineItem)}
        kwargs["items"] = [LineItem(**{k: v for k, v in i.items() if k in line_fields})
                           for i in data.get("items", [])]
        draft = cls(**kwargs)
        if draft.state not in FSMState.ALL:
            draft.state = FSMState.BROWSING
        return draft


# ----------------------------------------------------------------------------
# Dual-backed draft store
# ----------------------------------------------------------------------------


class DraftStore:
    """Redis (authoritative across restarts) + bounded process-local LRU/TTL mirror (read first)."""

    def __init__(self, redis_url: str = "", *, redis_client: Any = None, ttl: int = DRAFT_TTL_SECONDS,
                 max_local: int = MAX_LOCAL_DRAFTS) -> None:
        self.ttl = ttl
        self.max_local = max_local
        self._local: "OrderedDict[str, Tuple[float, str]]" = OrderedDict()
        self._redis = redis_client
        if self._redis is None and (redis_url or "").strip():
            try:
                import redis.asyncio as aioredis

                self._redis = aioredis.from_url(
                    redis_url.strip(), decode_responses=True, socket_timeout=1.5,
                    socket_connect_timeout=1.5, health_check_interval=0,
                )
            except Exception as exc:  # noqa: BLE001
                logger.error("Draft store Redis init failed (%s); RAM mirror only.", exc)

    @staticmethod
    def key(agent_id: str, session_id: str) -> str:
        return f"voxera:draft:{agent_id}:{session_id}"

    @property
    def backend_name(self) -> str:
        return "redis+ram" if self._redis is not None else "ram"

    # ---- RAM mirror ----
    def _local_put(self, key: str, payload: str) -> None:
        self._local[key] = (time.monotonic() + self.ttl, payload)
        self._local.move_to_end(key)
        while len(self._local) > self.max_local:
            self._local.popitem(last=False)

    def _local_get(self, key: str) -> Optional[str]:
        entry = self._local.get(key)
        if entry is None:
            return None
        expires, payload = entry
        if expires <= time.monotonic():
            self._local.pop(key, None)
            return None
        self._local[key] = (time.monotonic() + self.ttl, payload)  # sliding TTL
        self._local.move_to_end(key)
        return payload

    # ---- public API ----
    def save_local(self, draft: SessionDraft) -> str:
        """Synchronous RAM write (0ms). Returns the JSON payload to hand to `persist_remote`."""
        draft.updated_at = time.time()
        payload = draft.to_json()
        self._local_put(self.key(draft.agent_id, draft.session_id), payload)
        return payload

    async def persist_remote(self, agent_id: str, session_id: str, payload: str) -> None:
        """Best-effort Redis write; run as a background task. Never raises."""
        if self._redis is None:
            return
        try:
            await asyncio.wait_for(self._redis.set(self.key(agent_id, session_id), payload, ex=self.ttl), timeout=1.5)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Draft Redis write failed (%s); RAM mirror keeps the call alive.", type(exc).__name__)

    async def save(self, draft: SessionDraft) -> None:
        payload = self.save_local(draft)
        await self.persist_remote(draft.agent_id, draft.session_id, payload)

    async def load(self, agent_id: str, session_id: str) -> Optional[SessionDraft]:
        key = self.key(agent_id, session_id)
        payload = self._local_get(key)
        if payload is None and self._redis is not None:
            try:
                payload = await asyncio.wait_for(self._redis.get(key), timeout=1.5)
            except Exception as exc:  # noqa: BLE001
                logger.warning("Draft Redis read failed (%s); treating as miss.", type(exc).__name__)
                payload = None
            if payload:
                self._local_put(key, payload)  # repopulate the mirror after a restart / eviction
        if not payload:
            return None
        try:
            return SessionDraft.from_json(payload)
        except Exception:  # noqa: BLE001
            logger.warning("Corrupt draft payload for %s; discarding.", key)
            return None

    async def clear(self, agent_id: str, session_id: str) -> None:
        key = self.key(agent_id, session_id)
        self._local.pop(key, None)
        if self._redis is not None:
            try:
                await self._redis.delete(key)
            except Exception:  # noqa: BLE001
                pass


_store: Optional[DraftStore] = None


def get_draft_store() -> DraftStore:
    global _store
    if _store is None:
        _store = DraftStore(redis_url=settings.REDIS_URL)
    return _store


# ----------------------------------------------------------------------------
# State-scoped tool schemas (small prompts for fast Groq models)
# ----------------------------------------------------------------------------


def _tool(name: str, description: str, properties: Dict[str, Any], required: Iterable[str] = ()) -> Dict[str, Any]:
    return {"type": "function", "function": {
        "name": name, "description": description,
        "parameters": {"type": "object", "properties": properties, "required": list(required)},
    }}


_UPDATE_DRAFT_TOOL = _tool(
    "update_draft",
    "Add new items or remove items from the caller's order. NEVER use add_items for corrections ('nahi bas X', 'sirf X'). Never include prices.",
    {
        "add_items": {"type": "array", "items": {"type": "object", "properties": {
            "raw_name": {"type": "string", "description": "item as the caller said it"},
            "variant_hint": {"type": "string", "description": "Half/Full/Small/Large etc, ONLY if the caller explicitly stated it"},
            "qty": {"type": "integer", "description": "quantity, default 1"},
        }, "required": ["raw_name"]}},
        "remove_items": {"type": "array", "items": {"type": "string"}},
        "done_adding": {"type": "boolean", "description": "true only when the caller says that is everything"},
    },
)
_SET_CART_ITEMS_TOOL = _tool(
    "set_cart_items",
    "Atomically REPLACE the entire cart with the exact final list of items the caller wants. "
    "ALWAYS call this (never update_draft add_items) when the caller corrects, replaces, or narrows their order "
    "(e.g. 'nahi bas X', 'sirf X kar do', 'bas 1 half', 'X hata do', 'X nahi Y').",
    {
        "items": {"type": "array", "items": {"type": "object", "properties": {
            "item_name": {"type": "string", "description": "item name"},
            "variant": {"type": "string", "description": "Half/Full/Small/Large etc, ONLY if the caller explicitly stated it"},
            "quantity": {"type": "integer", "description": "exact final quantity, default 1"},
        }, "required": ["item_name"]}},
        "done_adding": {"type": "boolean", "description": "true only when the caller says that is everything"},
    },
    ["items"],
)
_SET_ITEM_QUANTITY_TOOL = _tool(
    "set_item_quantity",
    "Set the ABSOLUTE quantity for one item in the cart (never additive; quantity=0 removes the item).",
    {
        "item_name": {"type": "string", "description": "item name"},
        "variant": {"type": "string", "description": "Half/Full/Small/Large etc, ONLY if caller explicitly stated it"},
        "quantity": {"type": "integer", "description": "absolute final quantity (0 removes item)"},
    },
    ["item_name", "quantity"],
)
_CHECK_SLOT_TOOL = _tool(
    "check_slot", "Check/select an appointment time slot for the caller.",
    {"preferred_time": {"type": "string", "description": "the time the caller asked for"}},
    ["preferred_time"],
)
_SET_DETAILS_TOOL = _tool(
    "set_customer_details",
    "Save the caller's name and 10-digit phone number. Call this immediately whenever the caller provides "
    "their name or 'Name, Phone' (even as a short 1-2 word reply like 'Gautam' or 'Gautam, 9876543210').",
    {"name": {"type": "string"}, "phone": {"type": "string", "description": "10-digit phone if provided"}}, ["name"],
)
_COMMIT_TOOL = _tool(
    "commit_order",
    "Place the order. Call ONLY after you read the total back and the caller clearly said yes.",
    {"user_explicitly_confirmed": {"type": "boolean"}}, ["user_explicitly_confirmed"],
)
_CHECK_ORDER_STATUS_TOOL = _tool(
    "check_order_status",
    "Look up an existing order or appointment status from orders_bookings. SECURITY: NEVER call with name alone or a partial phone. "
    "You MUST verify caller identity with at least TWO matching details: (order_code + 10-digit customer_phone), "
    "(order_code + customer_name), or (10-digit customer_phone + customer_name).",
    {
        "order_code": {"type": "string", "description": "public order code like VX-4092"},
        "customer_phone": {"type": "string", "description": "full 10-digit customer phone number"},
        "customer_name": {"type": "string", "description": "customer full/first name for identity verification"},
    },
)


def tools_for_state(state: str, business_type: str = "order") -> List[Dict[str, Any]]:
    appointment = business_type == "appointment"
    if state == FSMState.COLLECTING_DETAILS:
        tools = [_SET_DETAILS_TOOL, _UPDATE_DRAFT_TOOL]
        if appointment:
            tools.append(_CHECK_SLOT_TOOL)
    elif state == FSMState.AWAITING_CONFIRM:
        tools = [_COMMIT_TOOL, _UPDATE_DRAFT_TOOL]
    else:  # BROWSING / COLLECTING_ITEMS / COMMITTED (a new add_item starts a new order)
        tools = [_UPDATE_DRAFT_TOOL]
        if appointment:
            tools.append(_CHECK_SLOT_TOOL)
    tools.append(_CHECK_ORDER_STATUS_TOOL)
    return tools


def tool_names_for_state(state: str, business_type: str = "order") -> set:
    return {t["function"]["name"] for t in tools_for_state(state, business_type)}


# ----------------------------------------------------------------------------
# Helpers
# ----------------------------------------------------------------------------


_DEVANAGARI_DIGITS = str.maketrans("०१२३४५६७८९", "0123456789")


def normalize_phone_digits(raw: Optional[str]) -> str:
    """Convert Devanagari digits (U+0966..U+096F) to ASCII 0-9, strip separators, and strip +91/91/0."""
    if not raw:
        return ""
    ascii_text = str(raw).translate(_DEVANAGARI_DIGITS)
    digits = re.sub(r"[^0-9]", "", ascii_text)
    if len(digits) == 12 and digits.startswith("91"):
        digits = digits[2:]
    elif len(digits) == 11 and digits.startswith("0"):
        digits = digits[1:]
    return digits


_AFFIRM_CORE = frozenset({
    # English / Hinglish
    "haan", "ha", "han", "haanji", "hanji", "ji", "yes", "yeah", "yep", "yup",
    "ok", "okay", "confirm", "confirmed", "bilkul", "done", "pakka", "sure",
    "definitely", "proceed", "theek", "thik", "sahi",
    # Devanagari Hindi
    "हाँ", "हां", "हाँजी", "हांजी", "जी", "यस", "ओके", "कन्फर्म", "कंफर्म",
    "बिलकुल", "बिल्कुल", "डन", "पक्का", "ठीक", "सही",
})
_AFFIRM_FILLERS = frozenset({
    "order", "place", "book", "please", "pls", "plz", "aap", "ise", "yeh", "ye",
    "kar", "karo", "kijiye", "dijiye", "den", "de", "do", "hai", "hain", "bhai", "sir", "maam",
    "ऑर्डर", "प्लेस", "बुक", "प्लीज", "आप", "इसे", "यह", "ये",
    "कर", "करो", "कीजिए", "दीजिए", "दें", "दे", "दो", "है", "जी", "भाई", "सर",
})
_AFFIRM_PHRASES = (
    "ji haan", "theek hai", "thik hai", "sahi hai", "kar do", "kar dijiye", "kar den",
    "place kar do", "order kar do",
    "जी हाँ", "जी हां", "ठीक है", "सही है", "कर दो", "कर दीजिए", "कर दें",
    "ऑर्डर कर दो", "प्लेस कर दो", "ऑर्डर प्लेस कर दो", "कन्फर्म कर दो", "कंफर्म कर दो",
)
_NEGATION_OR_EDIT_WORDS = frozenset({
    "nahi", "nhi", "na", "naa", "no", "nope", "not", "mat", "ruko", "ruk", "rukiye",
    "wait", "hold", "stop", "cancel", "change", "badal", "badlo", "hata", "hatao",
    "add", "jodo", "remove", "edit", "galat", "wrong", "aur", "par", "lekin", "but",
    "instead", "kya", "kyu", "kyun", "kaise", "kitna", "kaunsa", "discount", "menu",
    "price", "rate", "naam", "name", "phone", "number",
    "नहीं", "नही", "ना", "मत", "रुको", "रुक", "रुकिए", "कैंसल", "कैंसिल",
    "चेंज", "बदल", "बदलो", "बदलना", "हटा", "हटाओ", "ऐड", "जोड़", "जोड़ो",
    "रिमूव", "एडिट", "गलत", "और", "पर", "लेकिन", "क्या", "क्यों", "कैसे", "कितना",
    "कौनसा", "मेनू", "प्राइस", "रेट", "नाम", "नंबर",
})
_NEGATION_OR_EDIT_SUBSTRINGS = ("hata", "badal", "remov", "cancel", "हटा", "बदल", "कैंसल", "कैंसिल")


def _is_pure_affirmative(text: Optional[str]) -> bool:
    """True only when a short bilingual (Latin + Devanagari) utterance clearly confirms without edits or negation."""
    if not text or not isinstance(text, str):
        return False
    cleaned = text.strip()
    if not cleaned or "?" in cleaned:
        return False
    lowered = cleaned.lower()
    if any(sub in lowered for sub in _NEGATION_OR_EDIT_SUBSTRINGS):
        return False
    tokens = re.findall(r"[a-z0-9\u0900-\u097F]+", lowered)
    if not tokens or len(tokens) > 7:
        return False
    if any(tok in _NEGATION_OR_EDIT_WORDS for tok in tokens):
        return False
    allowed = _AFFIRM_CORE | _AFFIRM_FILLERS
    if any(tok not in allowed for tok in tokens):
        return False
    joined = " ".join(tokens)
    return any(tok in _AFFIRM_CORE for tok in tokens) or any(p in joined for p in _AFFIRM_PHRASES)


def _as_list(value: Any) -> List[Any]:
    if value is None:
        return []
    if isinstance(value, list):
        return value
    return [value]


def _coerce_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        s = value.strip().lower()
        return s in ("true", "yes", "haan", "ha", "han", "ji", "1") or _is_pure_affirmative(value)
    return False


def _coerce_qty(value: Any) -> Tuple[Optional[int], Optional[str]]:
    if value is None or value == "":
        return 1, None
    if isinstance(value, bool):
        return None, "quantity must be a whole number"
    try:
        if isinstance(value, float):
            if value != int(value):
                return None, "quantity must be a whole number"
            value = int(value)
        qty = int(str(value).strip())
    except (TypeError, ValueError):
        return None, "quantity must be a whole number"
    if qty <= 0:
        return None, "quantity must be at least 1"
    return qty, None


def _options_for(items: Iterable[CatalogItemSnapshot]) -> List[Dict[str, Any]]:
    out = []
    for it in items:
        out.append({"name": it.name, "price": fmt_money(it.price),
                    "variants": [{"label": str(v.get("label")), "price": fmt_money(v.get("price", 0))}
                                 for v in (it.variants or [])]})
    return out


def _summary_entries(draft: SessionDraft) -> List[Dict[str, Any]]:
    entries = []
    for l in draft.items:
        price = Decimal(l.unit_price)
        snap = CatalogItemSnapshot(id=l.item_id, name=l.name, category="", price=price, in_stock=True)
        variant = {"label": l.variant_label, "price": str(price)} if l.variant_label else None
        entries.append({"item": snap, "variant": variant, "qty": l.qty})
    return entries


def draft_summary_dict(draft: SessionDraft) -> Dict[str, Any]:
    summary = compute_verified_draft(_summary_entries(draft))  # Decimal math, raises on bad qty
    return {
        "state": draft.state,
        "items": [{"name": l.name, "variant": l.variant_label, "qty": l.qty,
                   "unit_price": fmt_money(l.unit_price), "line_total": fmt_money(dl.line_total)}
                  for l, dl in zip(draft.items, summary.lines)],
        "total": fmt_money(summary.total),
        "slot": draft.slot_label,
        "customer_name": draft.customer_name or None,
        "customer_phone_set": bool(draft.customer_phone),
        "confirmation_prompted": draft.confirmation_prompted,
    }


def build_readback(draft: SessionDraft) -> str:
    parts = [f"{l.qty} {l.name}" + (f" {l.variant_label}" if l.variant_label else "") for l in draft.items]
    if draft.slot_label:
        parts.append(f"slot {draft.slot_label}")
    body = " aur ".join(parts) if parts else "aapki booking"
    total = f", total ₹{fmt_money(draft.verified_total)}" if draft.items else ""
    return f"{body}{total}. Kya main ise confirm kar dun?"


def reset_for_new_order(draft: SessionDraft) -> None:
    """COMMITTED -> fresh order. Keeps name/phone (same caller) and the last committed code."""
    draft.items = []
    draft.clarification_attempts = {}
    draft.slot_id = None
    draft.slot_label = None
    draft.confirmation_prompted = False
    draft.readback_pending = False
    draft.state = FSMState.BROWSING


def refresh_prices(draft: SessionDraft, snapshot: AgentCatalogSnapshot) -> bool:
    """Re-syncs line prices with the cached verified catalog. Returns True if any price changed."""
    changed = False
    for line in draft.items:
        snap = snapshot.item_by_id(line.item_id)
        if snap is None:
            continue
        if line.variant_label:
            v = next((v for v in snap.variants if str(v.get("label", "")).lower() == line.variant_label.lower()), None)
            new = Decimal(str(v["price"])) if v else Decimal(line.unit_price)
        else:
            new = snap.price
        if new.quantize(_CENTS) != Decimal(line.unit_price).quantize(_CENTS):
            line.unit_price = str(new.quantize(_CENTS))
            changed = True
        line.name = snap.name
    if changed and draft.state == FSMState.AWAITING_CONFIRM:
        draft.confirmation_prompted = False
        draft.readback_pending = True
    return changed


def details_complete(draft: SessionDraft, business_type: str) -> bool:
    if not draft.customer_name.strip():
        return False
    if business_type == "appointment" and not draft.slot_id:
        return False
    return draft.has_content()


def can_commit(draft: SessionDraft, business_type: str, user_explicitly_confirmed: bool) -> Tuple[bool, str]:
    """Deterministic commit gate. Returns (ok, reason_code)."""
    if not draft.has_content():
        return False, "empty_draft"
    if business_type == "appointment" and not draft.slot_id:
        return False, "missing_slot"
    if not draft.customer_name.strip():
        return False, "missing_customer_details"
    if not draft.confirmation_prompted:
        return False, "confirmation_not_prompted"
    if user_explicitly_confirmed is not True:
        return False, "user_not_confirmed"
    if draft.state != FSMState.AWAITING_CONFIRM:
        return False, "state_not_awaiting_confirm"
    return True, "ok"


_CHECKOUT_INTENT_RE = re.compile(
    r"\b(?:confirm|checkout|proceed|finalize|finish|place\s+(?:the\s+)?order|order\s+place|"
    r"bas\s+itna(?:\s+hi)?|itna\s+hi|aur\s+kuch\s+nahi|kuch\s+(?:aur\s+)?nahi|"
    r"nothing\s+else|that'?s\s+(?:all|it)|all\s+done|ho\s+gaya|order\s+kar\s+do|book\s+kar\s+do|"
    r"pack\s+kar|bill\s+(?:bana|kar))\b"
    r"|(?:कन्फर्म|कंफर्म|बस\s+इतना(?:\s+ही)?|इतना\s+ही|और\s+कुछ\s+नहीं|ऑर्डर\s+कर\s+दो|बुक\s+कर\s+दो|हो\s+गया)",
    re.IGNORECASE,
)


def _has_checkout_intent(user_message: Optional[str]) -> bool:
    if user_message is None:
        return True  # Direct unit tests without user_message retain explicit done_adding control
    return bool(_CHECKOUT_INTENT_RE.search(user_message))


def render_cart_text(draft: SessionDraft) -> str:
    return ", ".join(
        f"{l.qty} {l.name}" + (f" {l.variant_label}" if l.variant_label else "") + f" ₹{fmt_money(l.line_total)}"
        for l in draft.items
    )


_SPOKEN_TOTAL_RE = re.compile(
    r"(\b(?:total|kul|grand\s*total|subtotal|bill)\s*(?:amount|price|rakam|ban\s*gaya|hua|hota\s*hai|is|hai|=|:|of)?\s*(?:₹|rs\.?|inr)?\s*)(\d[\d,]*(?:\.\d{1,2})?)",
    re.IGNORECASE,
)
_SPOKEN_CURRENCY_RE = re.compile(
    r"(?:₹|\brs\.?|\binr)\s*(\d[\d,]*(?:\.\d{1,2})?)|(\d[\d,]*(?:\.\d{1,2})?)\s*(?:rupees?|rupaye|rupay|rs\b\.?|₹|/-)",
    re.IGNORECASE,
)
_ASK_NAME_RE = re.compile(r"[^.?!।]*\bnaam\b[^.?!।]*[?.!।]?", re.IGNORECASE)
_REASK_CONFIRM_RE = re.compile(r"[^.?!।]*\bconfirm\s+kar(?:o|u|na|un|dun|doon|ein|en)?\b[^.?!।]*[?.!।]?", re.IGNORECASE)


def enforce_verified_cart_total(
    reply: str,
    draft: SessionDraft,
    *,
    cart_mutated: bool = False,
    user_message: Optional[str] = None,
) -> str:
    """Deterministic post-LLM numeric + state guard: fixes any wrong/missing spoken total
    against exact draft.verified_total and suppresses premature name/confirm prompts."""
    text = (reply or "").strip()

    # Never re-ask confirmation once the order has been committed
    if draft.state == FSMState.COMMITTED:
        if _REASK_CONFIRM_RE.search(text):
            cleaned = _REASK_CONFIRM_RE.sub("", text).strip()
            code = (draft.last_committed_order_code or "").lstrip("#")
            if cleaned and (not code or code in cleaned):
                return cleaned
            code_part = f" Order code #{code}, total ₹{fmt_money(draft.verified_total)}." if code else ""
            return f"Aapka order confirm ho gaya.{code_part} Dhanyavaad!".strip()
        return text

    # Suppress premature name prompt while caller is still collecting/editing items without checkout intent
    if (
        draft.state == FSMState.COLLECTING_ITEMS
        and not _has_checkout_intent(user_message)
        and _ASK_NAME_RE.search(text)
    ):
        cleaned = _ASK_NAME_RE.sub("", text).strip()
        text = (cleaned + " Aur kuch add karna hai, ya order confirm karein?").strip()

    if not draft.items:
        return text

    verified = draft.verified_total.quantize(_CENTS)
    total_str = fmt_money(verified)

    # 1. Fix any explicitly stated total that disagrees with exact draft.verified_total
    def _fix_total_match(m: re.Match[str]) -> str:
        raw_num = m.group(2).replace(",", "").rstrip(".")
        try:
            val = Decimal(raw_num).quantize(_CENTS)
        except InvalidOperation:
            return m.group(0)
        if val != verified:
            prefix = m.group(1)
            if "₹" not in prefix and "rs" not in prefix.lower() and "inr" not in prefix.lower():
                return f"{prefix}₹{total_str}"
            return f"{prefix}{total_str}"
        return m.group(0)

    text = _SPOKEN_TOTAL_RE.sub(_fix_total_match, text)

    # 2. Check for any remaining hallucinated currency figure (not matching any item price/line total/verified total)
    valid_amounts: Set[Decimal] = {verified}
    running = Decimal("0.00")
    for line in draft.items:
        valid_amounts.add(Decimal(line.unit_price).quantize(_CENTS))
        valid_amounts.add(line.line_total.quantize(_CENTS))
        running += line.line_total
        valid_amounts.add(running.quantize(_CENTS))

    bad_currency = False
    for cm in _SPOKEN_CURRENCY_RE.finditer(text):
        raw_num = (cm.group(1) or cm.group(2) or "").replace(",", "").rstrip(".")
        try:
            if Decimal(raw_num).quantize(_CENTS) not in valid_amounts:
                bad_currency = True
                break
        except InvalidOperation:
            continue

    if bad_currency:
        tail = (
            build_readback(draft)
            if draft.state == FSMState.AWAITING_CONFIRM
            else (
                "Order confirm karne ke liye aapka naam aur 10-digit mobile number bata dijiye?"
                if draft.state == FSMState.COLLECTING_DETAILS and not draft.customer_name
                else "Aur kuch add karna hai, ya order confirm karein?"
            )
        )
        return f"{render_cart_text(draft)} — Total ₹{total_str}. {tail}"

    # 3. If cart was mutated and the verified total was completely omitted, prepend exact summary + total
    if cart_mutated and total_str not in text.replace(",", ""):
        summary_line = f"{render_cart_text(draft)} — Total ₹{total_str}."
        text = f"{summary_line} {text}" if text else f"{summary_line} Aur kuch add karna hai, ya order confirm karein?"

    return text


def _advance_state(draft: SessionDraft, snapshot: AgentCatalogSnapshot, business_type: str,
                   *, done_adding: bool = False, clean: bool = True,
                   cart_mutated: bool = False, user_message: Optional[str] = None) -> None:
    """The single place where FSM states change after a tool call."""
    if draft.state == FSMState.COMMITTED:
        return
    if not draft.has_content():
        draft.state = FSMState.BROWSING
        draft.confirmation_prompted = False
        draft.readback_pending = False
        return
    if draft.state == FSMState.BROWSING:
        draft.state = FSMState.COLLECTING_ITEMS

    eff_done = done_adding and _has_checkout_intent(user_message)
    # Never stay stuck in COLLECTING_DETAILS nagging for name when caller is still adding/editing items
    if (
        draft.state == FSMState.COLLECTING_DETAILS
        and cart_mutated
        and user_message is not None
        and not _has_checkout_intent(user_message)
        and not draft.customer_name.strip()
    ):
        draft.state = FSMState.COLLECTING_ITEMS
        draft.confirmation_prompted = False
        draft.readback_pending = False
        return

    auto_ready = (business_type == "appointment" and bool(draft.slot_id)
                  and (bool(draft.items) or not snapshot.items))
    if draft.state == FSMState.COLLECTING_ITEMS and clean and (eff_done or auto_ready):
        draft.state = FSMState.COLLECTING_DETAILS
    if draft.state in (FSMState.COLLECTING_DETAILS, FSMState.AWAITING_CONFIRM):
        if details_complete(draft, business_type):
            if draft.state != FSMState.AWAITING_CONFIRM:
                draft.state = FSMState.AWAITING_CONFIRM
                draft.confirmation_prompted = False
                draft.readback_pending = True
        else:
            draft.state = FSMState.COLLECTING_DETAILS
            draft.confirmation_prompted = False
            draft.readback_pending = False


def finalize_turn(draft: SessionDraft, reply: str) -> str:
    """Called once per turn after the (guarded) reply is known. Marks the read-back as delivered so a
    LATER turn may commit; if the model skipped the verified total, substitutes a deterministic read-back."""
    if draft.state == FSMState.AWAITING_CONFIRM and not draft.confirmation_prompted and draft.readback_pending:
        if fmt_money(draft.verified_total) not in (reply or "").replace(",", ""):
            reply = build_readback(draft)
        draft.confirmation_prompted = True
        draft.readback_pending = False
    draft.updated_at = time.time()
    return reply


# ----------------------------------------------------------------------------
# Tool execution
# ----------------------------------------------------------------------------

CommitFn = Callable[[SessionDraft], Awaitable[Any]]  # returns order_commit.CommitResult
StatusFn = Callable[[Optional[str], Optional[str], Optional[str]], Awaitable[Dict[str, Any]]]


@dataclass
class ToolExecution:
    payload: Dict[str, Any]
    commit_result: Any = None


def _next_step(draft: SessionDraft, business_type: str) -> str:
    s = draft.state
    if s == FSMState.COLLECTING_ITEMS:
        return (
            f"State the items with quantities and exact verified total Rs {fmt_money(draft.verified_total)} "
            "(NEVER compute your own total). End with: 'Aur kuch add karna hai, ya order confirm karein?' "
            "DO NOT ask for the caller's name yet."
        )
    if s == FSMState.COLLECTING_DETAILS:
        if business_type == "appointment" and not draft.slot_id:
            return "Ask which time slot the caller wants, then call check_slot."
        if not draft.customer_name and not draft.customer_phone:
            return "Ask in one shot for the caller's name and 10-digit mobile number (e.g. 'Order confirm karne ke liye aapka naam aur 10-digit mobile number bata dijiye?')."
        if not draft.customer_name:
            return "Ask ONLY for the caller's name (phone is already captured; do NOT re-ask phone)."
        return "Details captured."
    if s == FSMState.AWAITING_CONFIRM:
        return (f"Read back the items with quantities and the verified total Rs {fmt_money(draft.verified_total)} and ask the caller "
                "to confirm. Do NOT call commit_order in this same turn, and do NOT ask for name/phone again.")
    if s == FSMState.COMMITTED:
        return "The order is placed. Give the order code and thank the caller."
    return "Nothing is in the draft yet. Help the caller choose items."


def _suggest_update(added: List[Dict[str, Any]], issues: List[Dict[str, Any]], draft: SessionDraft) -> str:
    if issues:
        i = issues[0]
        st, opts = i["status"], i.get("options") or []
        if st == "AMBIGUOUS" and opts:
            opts_desc = []
            for o in opts[:4]:
                name = o.get("name", "")
                if o.get("variants"):
                    v_str = " / ".join(f"{v['label']} ₹{v['price']}" for v in o["variants"])
                    opts_desc.append(f"{name} ({v_str})")
                elif o.get("price") is not None:
                    opts_desc.append(f"{name} ₹{o['price']}")
                else:
                    opts_desc.append(name)
            return f"Aap {' ya '.join(opts_desc)} mein se kaunsa chahenge?"
        if st == "NEEDS_VARIANT" and opts:
            vs = " ya ".join(f"{v['label']} ₹{v['price']}" for v in opts[0]["variants"])
            return f"{opts[0]['name']} {vs} mein chahiye?"
        if st == "OUT_OF_STOCK":
            alts = i.get("alternatives") or []
            tail = f" {' ya '.join(alts)} le sakte hain?" if alts else ""
            return f"Maaf kijiye, {i['raw_name']} abhi available nahi hai.{tail}"
        if st == "ESCALATE_EXIT":
            return "Maaf kijiye, main ise samajh nahi pa rahi. Main owner ka callback arrange kar deti hu."
        if st in ("INVALID_QUANTITY", "QTY_LIMIT"):
            return "Kitni quantity chahiye?"
        return "Maaf kijiye, ye item samajh nahi aaya. Dobara bata sakte hain?"
    if draft.state == FSMState.AWAITING_CONFIRM:
        return build_readback(draft)
    if draft.state == FSMState.COLLECTING_DETAILS:
        if not draft.customer_name and not draft.customer_phone:
            return "Order confirm karne ke liye aapka naam aur 10-digit mobile number bata dijiye?"
        return "Order confirm karne ke liye aapka naam bata dijiye?"
    if draft.items:
        return f"{render_cart_text(draft)} — Total ₹{fmt_money(draft.verified_total)}. Aur kuch add karna hai, ya order confirm karein?"
    return "Ji, kya chahiye aapko?"


def _find_line(draft: SessionDraft, snapshot: AgentCatalogSnapshot, raw: str) -> Optional[int]:
    q = normalize_mention(raw)
    if not q:
        return None
    best_idx, best = None, 0.0
    for idx, line in enumerate(draft.items):
        names = [line.name.lower()]
        snap = snapshot.item_by_id(line.item_id)
        if snap:
            names += [a.lower() for a in snap.aliases]
        score = max(fuzz.WRatio(q, n) for n in names)
        set_score = max(fuzz.token_set_ratio(q, n) for n in names)
        effective_score = max(score, set_score)
        # Check substring match (e.g. "coke" in "coca cola" or "diet coke")
        if any(q in n or n in q for n in names) and len(q) >= 3:
            effective_score = max(effective_score, 85.0)
        if effective_score > best:
            best_idx, best = idx, effective_score
    return best_idx if best >= REMOVE_MATCH_MIN_SCORE else None


_VARIANT_WORD_ALIASES: Dict[str, str] = {
    "full": "full", "फुल": "full",
    "half": "half", "हाफ": "half",
    "small": "small", "छोटा": "small", "chota": "small", "chhota": "small",
    "medium": "medium", "regular": "regular",
    "large": "large", "बड़ा": "large", "bada": "large",
    "quarter": "quarter",
}


def _sanitize_variant_hint(
    raw_name: str,
    variant_hint: Optional[str],
    snapshot: AgentCatalogSnapshot,
    draft: SessionDraft,
    user_message: Optional[str],
) -> Optional[str]:
    """Ensure multi-variant items never silently default when the caller didn't specify a variant."""
    if user_message is None:
        return variant_hint  # Direct unit test calls without conversational utterance

    probe = resolve_item_mention(raw_name, None, snapshot, prior_attempts=0)
    if probe.status != ResolutionStatus.NEEDS_VARIANT or not probe.item or len(probe.item.variants) <= 1:
        return variant_hint

    # Preserve variant if item+variant is already resolved in the cart (e.g. caller is adding a different item)
    if variant_hint and any(
        l.item_id == probe.item.id and (l.variant_label or "").lower() == variant_hint.strip().lower()
        for l in draft.items
    ):
        return variant_hint

    msg_norm = user_message.lower()
    for k, v in _VARIANT_WORD_ALIASES.items():
        if k in msg_norm:
            msg_norm = msg_norm.replace(k, f" {v} ")
    msg_tokens = set(re.findall(r"[a-z0-9\u0900-\u097F]+", msg_norm))

    item_labels = [str(v.get("label", "")).strip() for v in probe.item.variants if v.get("label")]
    spoken_labels = [lbl for lbl in item_labels if lbl.lower() in msg_tokens]
    if not spoken_labels:
        return None
    if variant_hint and variant_hint.strip().lower() not in [s.lower() for s in spoken_labels]:
        return spoken_labels[0]
    return variant_hint or spoken_labels[0]


def _attach_variant_fields(payload: Dict[str, Any], issues: List[Dict[str, Any]]) -> None:
    nv = next((i for i in issues if i["status"] == ResolutionStatus.NEEDS_VARIANT and i.get("options")), None)
    if nv:
        opt0 = nv["options"][0]
        payload["needs_variant"] = True
        payload["item"] = opt0["name"]
        payload["available_variants"] = [f"{v['label']} (₹{v['price']})" for v in opt0.get("variants", [])]


def _tool_update_draft(args: Dict[str, Any], draft: SessionDraft, snapshot: AgentCatalogSnapshot,
                       business_type: str, user_message: Optional[str] = None) -> Dict[str, Any]:
    # Persist customer name and phone if caller volunteered details early in update_draft
    in_name = args.get("name") or args.get("customer_name")
    if in_name:
        clean_n = re.sub(r"\s+", " ", str(in_name)).strip()[:160]
        if len(clean_n) >= 2 and clean_n.lower() not in {"unknown", "none", "null", "customer", "n/a"}:
            draft.customer_name = clean_n
    in_phone = args.get("phone") or args.get("customer_phone") or args.get("phone_optional")
    if in_phone:
        clean_p = normalize_phone_digits(str(in_phone))
        if 7 <= len(clean_p) <= 15:
            draft.customer_phone = clean_p

    add_raw = _as_list(args.get("add_items"))
    remove_raw = _as_list(args.get("remove_items"))
    done_adding = _coerce_bool(args.get("done_adding"))

    if draft.state == FSMState.COMMITTED:
        if not add_raw:
            code = draft.last_committed_order_code
            return {"ok": False, "error": "order_already_committed", "order_code": code, "state": draft.state,
                    "next_step": "Tell the caller their order is already placed; ask if they want a new order.",
                    "suggested_reply": f"Aapka order {code} pehle hi confirm ho chuka hai. Kuch naya order karna hai?"}
        reset_for_new_order(draft)

    changed = refresh_prices(draft, snapshot)
    removed: List[str] = []
    not_found: List[str] = []
    for entry in remove_raw:
        name = entry.get("raw_name") if isinstance(entry, dict) else entry
        idx = _find_line(draft, snapshot, str(name or ""))
        if idx is None:
            not_found.append(str(name))
        else:
            removed.append(draft.items.pop(idx).name)
            changed = True

    added: List[Dict[str, Any]] = []
    issues: List[Dict[str, Any]] = []
    for entry in add_raw:
        if not isinstance(entry, dict):
            continue
        raw_name = str(entry.get("raw_name") or entry.get("name") or "").strip()
        if not raw_name:
            continue
        hint = str(entry.get("variant_hint") or entry.get("variant") or "").strip()
        variant_hint = None if hint.lower() in ("", "none", "null", "n/a") else hint
        variant_hint = _sanitize_variant_hint(raw_name, variant_hint, snapshot, draft, user_message)
        qty, qty_err = _coerce_qty(entry.get("qty", entry.get("quantity", 1)))
        if qty is None:
            issues.append({"raw_name": raw_name, "status": "INVALID_QUANTITY", "message": qty_err, "options": []})
            continue

        key = normalize_mention(raw_name) or raw_name.lower()
        prior = draft.clarification_attempts.get(key, 0)
        res = resolve_item_mention(raw_name, variant_hint, snapshot, prior_attempts=prior)  # NEVER trusts LLM prices

        if res.status == ResolutionStatus.MATCHED and res.item is not None:
            item, variant = res.item, res.variant
            label = str(variant["label"]) if variant else None
            unit = Decimal(str(variant["price"])) if variant else item.price
            existing = next((l for l in draft.items
                             if l.item_id == item.id and (l.variant_label or None) == label), None)
            new_qty = qty + (existing.qty if existing else 0)
            if new_qty > MAX_QTY_PER_LINE:
                issues.append({"raw_name": raw_name, "status": "QTY_LIMIT",
                               "message": f"max {MAX_QTY_PER_LINE} per item", "options": []})
                continue
            if existing:
                existing.qty = new_qty
            else:
                draft.items.append(LineItem(item_id=item.id, name=item.name, qty=qty,
                                            unit_price=str(Decimal(unit).quantize(_CENTS)),
                                            variant_label=label, confidence=float(res.confidence)))
            draft.clarification_attempts.pop(key, None)
            added.append({"name": item.name, "variant": label, "qty": qty})
            changed = True
        elif res.status == ResolutionStatus.OUT_OF_STOCK:
            issues.append({"raw_name": raw_name, "status": "OUT_OF_STOCK", "message": res.message, "options": [],
                           "alternatives": [a.name for a in res.alternatives]})
        elif res.status == ResolutionStatus.ESCALATE_EXIT:
            issues.append({"raw_name": raw_name, "status": "ESCALATE_EXIT", "message": res.message,
                           "options": _options_for(res.candidates)})
        else:  # AMBIGUOUS / NEEDS_VARIANT / NO_MATCH
            draft.clarification_attempts[key] = prior + 1
            issues.append({"raw_name": raw_name, "status": res.status, "message": res.message,
                           "options": _options_for(res.candidates)})

    if changed and draft.state == FSMState.AWAITING_CONFIRM:
        draft.confirmation_prompted = False
        draft.readback_pending = True
    _advance_state(
        draft, snapshot, business_type,
        done_adding=done_adding, clean=not issues,
        cart_mutated=bool(added or removed), user_message=user_message,
    )

    payload: Dict[str, Any] = {
        "ok": (not issues) or bool(added or removed), "tool": "update_draft",
        "added": added, "removed": removed, "not_in_draft": not_found, "issues": issues,
        "draft": draft_summary_dict(draft), "state": draft.state,
        "next_step": _next_step(draft, business_type),
        "suggested_reply": _suggest_update(added, issues, draft),
    }
    _attach_variant_fields(payload, issues)
    if any(i["status"] == "ESCALATE_EXIT" for i in issues):
        payload["escalate"] = True
        payload["next_step"] = "Apologise and offer an owner callback. Do not keep asking the same question."
    return payload


def _tool_set_cart_items(args: Dict[str, Any], draft: SessionDraft, snapshot: AgentCatalogSnapshot,
                         business_type: str, user_message: Optional[str] = None) -> Dict[str, Any]:
    """Declarative replace-mode cart setter: atomically sets exact final items, preventing +1 stacking."""
    raw_items = _as_list(args.get("items") if "items" in args else args.get("cart_items"))
    done_adding = _coerce_bool(args.get("done_adding"))

    if draft.state == FSMState.COMMITTED:
        reset_for_new_order(draft)

    new_lines: List[LineItem] = []
    set_entries: List[Dict[str, Any]] = []
    issues: List[Dict[str, Any]] = []

    for entry in raw_items:
        if not isinstance(entry, dict):
            continue
        raw_name = str(entry.get("item_name") or entry.get("raw_name") or entry.get("name") or "").strip()
        if not raw_name:
            continue
        hint = str(entry.get("variant") or entry.get("variant_hint") or "").strip()
        variant_hint = None if hint.lower() in ("", "none", "null", "n/a") else hint
        variant_hint = _sanitize_variant_hint(raw_name, variant_hint, snapshot, draft, user_message)
        qty, qty_err = _coerce_qty(entry.get("quantity", entry.get("qty", 1)))
        if qty is None:
            issues.append({"raw_name": raw_name, "status": "INVALID_QUANTITY", "message": qty_err, "options": []})
            continue
        if qty > MAX_QTY_PER_LINE:
            issues.append({"raw_name": raw_name, "status": "QTY_LIMIT",
                           "message": f"max {MAX_QTY_PER_LINE} per item", "options": []})
            continue

        key = normalize_mention(raw_name) or raw_name.lower()
        prior = draft.clarification_attempts.get(key, 0)
        res = resolve_item_mention(raw_name, variant_hint, snapshot, prior_attempts=prior)

        if res.status == ResolutionStatus.MATCHED and res.item is not None:
            item, variant = res.item, res.variant
            label = str(variant["label"]) if variant else None
            unit = Decimal(str(variant["price"])) if variant else item.price
            existing = next((l for l in new_lines if l.item_id == item.id and (l.variant_label or None) == label), None)
            if existing:
                existing.qty = min(MAX_QTY_PER_LINE, existing.qty + qty)
            else:
                new_lines.append(LineItem(
                    item_id=item.id, name=item.name, qty=qty,
                    unit_price=str(Decimal(unit).quantize(_CENTS)),
                    variant_label=label, confidence=float(res.confidence),
                ))
            draft.clarification_attempts.pop(key, None)
            set_entries.append({"name": item.name, "variant": label, "qty": qty})
        elif res.status == ResolutionStatus.OUT_OF_STOCK:
            issues.append({"raw_name": raw_name, "status": "OUT_OF_STOCK", "message": res.message, "options": [],
                           "alternatives": [a.name for a in res.alternatives]})
        elif res.status == ResolutionStatus.ESCALATE_EXIT:
            issues.append({"raw_name": raw_name, "status": "ESCALATE_EXIT", "message": res.message,
                           "options": _options_for(res.candidates)})
        else:
            draft.clarification_attempts[key] = prior + 1
            issues.append({"raw_name": raw_name, "status": res.status, "message": res.message,
                           "options": _options_for(res.candidates)})

    # Replace cart atomically whenever items resolved cleanly, cart is explicitly cleared, or
    # a narrowing replacement encountered NEEDS_VARIANT/AMBIGUOUS/OUT_OF_STOCK (drop stale items).
    if not issues or not raw_items or new_lines or any(
        i["status"] in (ResolutionStatus.NEEDS_VARIANT, ResolutionStatus.AMBIGUOUS, ResolutionStatus.OUT_OF_STOCK)
        for i in issues
    ):
        draft.items = new_lines

    if draft.state == FSMState.AWAITING_CONFIRM:
        draft.confirmation_prompted = False
        draft.readback_pending = bool(draft.items)
    _advance_state(
        draft, snapshot, business_type,
        done_adding=done_adding, clean=not issues,
        cart_mutated=True, user_message=user_message,
    )

    payload: Dict[str, Any] = {
        "ok": not issues, "tool": "set_cart_items", "replaced": True,
        "added": set_entries, "issues": issues,
        "draft": draft_summary_dict(draft), "state": draft.state,
        "next_step": _next_step(draft, business_type),
        "suggested_reply": _suggest_update(set_entries, issues, draft),
    }
    _attach_variant_fields(payload, issues)
    if any(i["status"] == "ESCALATE_EXIT" for i in issues):
        payload["escalate"] = True
        payload["next_step"] = "Apologise and offer an owner callback. Do not keep asking the same question."
    return payload


def _tool_set_item_quantity(args: Dict[str, Any], draft: SessionDraft, snapshot: AgentCatalogSnapshot,
                            business_type: str, user_message: Optional[str] = None) -> Dict[str, Any]:
    """Sets an ABSOLUTE quantity for one item (never additive). quantity=0 removes the item."""
    raw_name = str(args.get("item_name") or args.get("raw_name") or args.get("name") or "").strip()
    if not raw_name:
        return {"ok": False, "tool": "set_item_quantity", "error": "item_name_required", "state": draft.state,
                "next_step": "Ask which item quantity to update.", "suggested_reply": "Kis item ki quantity badalni hai?"}

    raw_qty = args.get("quantity", args.get("qty", 1))
    try:
        qty_int = int(str(raw_qty).strip())
    except (TypeError, ValueError):
        return {"ok": False, "tool": "set_item_quantity", "error": "invalid_quantity", "state": draft.state,
                "next_step": "Ask for a valid whole number quantity.", "suggested_reply": "Kitni quantity chahiye?"}

    if qty_int <= 0:
        idx = _find_line(draft, snapshot, raw_name)
        removed = [draft.items.pop(idx).name] if idx is not None else []
        if draft.state == FSMState.AWAITING_CONFIRM:
            draft.confirmation_prompted = False
            draft.readback_pending = bool(draft.items)
        _advance_state(draft, snapshot, business_type, cart_mutated=bool(removed), user_message=user_message)
        return {"ok": bool(removed), "tool": "set_item_quantity", "removed": removed,
                "draft": draft_summary_dict(draft), "state": draft.state,
                "next_step": _next_step(draft, business_type),
                "suggested_reply": _suggest_update([], [], draft)}

    if qty_int > MAX_QTY_PER_LINE:
        return {"ok": False, "tool": "set_item_quantity", "error": "qty_limit", "state": draft.state,
                "next_step": f"Max {MAX_QTY_PER_LINE} per item.", "suggested_reply": "Itni zyada quantity ek item mein nahi ho sakti."}

    hint = str(args.get("variant") or args.get("variant_hint") or "").strip()
    variant_hint = None if hint.lower() in ("", "none", "null", "n/a") else hint
    variant_hint = _sanitize_variant_hint(raw_name, variant_hint, snapshot, draft, user_message)

    key = normalize_mention(raw_name) or raw_name.lower()
    prior = draft.clarification_attempts.get(key, 0)
    res = resolve_item_mention(raw_name, variant_hint, snapshot, prior_attempts=prior)

    if res.status == ResolutionStatus.MATCHED and res.item is not None:
        item, variant = res.item, res.variant
        label = str(variant["label"]) if variant else None
        unit = Decimal(str(variant["price"])) if variant else item.price
        existing = next((l for l in draft.items if l.item_id == item.id and (l.variant_label or None) == label), None)
        if existing:
            existing.qty = qty_int  # ABSOLUTE overwrite, never +=
            existing.unit_price = str(Decimal(unit).quantize(_CENTS))
        else:
            draft.items.append(LineItem(
                item_id=item.id, name=item.name, qty=qty_int,
                unit_price=str(Decimal(unit).quantize(_CENTS)),
                variant_label=label, confidence=float(res.confidence),
            ))
        draft.clarification_attempts.pop(key, None)
        if draft.state == FSMState.AWAITING_CONFIRM:
            draft.confirmation_prompted = False
            draft.readback_pending = True
        _advance_state(draft, snapshot, business_type, cart_mutated=True, user_message=user_message)
        set_entry = [{"name": item.name, "variant": label, "qty": qty_int}]
        return {"ok": True, "tool": "set_item_quantity", "added": set_entry, "issues": [],
                "draft": draft_summary_dict(draft), "state": draft.state,
                "next_step": _next_step(draft, business_type),
                "suggested_reply": _suggest_update(set_entry, [], draft)}

    issues = [{"raw_name": raw_name, "status": res.status, "message": res.message,
               "options": _options_for(res.candidates),
               "alternatives": [a.name for a in res.alternatives] if res.status == ResolutionStatus.OUT_OF_STOCK else []}]
    draft.clarification_attempts[key] = prior + 1
    _advance_state(draft, snapshot, business_type, clean=False, user_message=user_message)
    payload: Dict[str, Any] = {
        "ok": False, "tool": "set_item_quantity", "issues": issues,
        "draft": draft_summary_dict(draft), "state": draft.state,
        "next_step": _next_step(draft, business_type),
        "suggested_reply": _suggest_update([], issues, draft),
    }
    _attach_variant_fields(payload, issues)
    return payload


def _tool_set_details(args: Dict[str, Any], draft: SessionDraft, snapshot: AgentCatalogSnapshot,
                      business_type: str) -> Dict[str, Any]:
    name = re.sub(r"\s+", " ", str(args.get("name") or "")).strip()[:160]
    if len(name) < 2 or name.lower() in {"unknown", "none", "null", "customer", "n/a"}:
        return {"ok": False, "tool": "set_customer_details", "error": "name_required", "state": draft.state,
                "next_step": "Ask the caller for their name.", "suggested_reply": "Aapka naam kya hai?"}
    digits = normalize_phone_digits(str(args.get("phone") or args.get("phone_optional") or ""))
    draft.customer_name = name
    if 7 <= len(digits) <= 15:
        draft.customer_phone = digits
    _advance_state(draft, snapshot, business_type)
    missing = []
    if business_type == "appointment" and not draft.slot_id:
        missing.append("slot")
    if not draft.has_content():
        missing.append("items")
    return {"ok": True, "tool": "set_customer_details", "missing": missing, "draft": draft_summary_dict(draft),
            "state": draft.state, "next_step": _next_step(draft, business_type),
            "suggested_reply": build_readback(draft) if draft.state == FSMState.AWAITING_CONFIRM
            else "Kaunsa time slot chahiye?"}


def _tool_check_slot(args: Dict[str, Any], draft: SessionDraft, snapshot: AgentCatalogSnapshot,
                     business_type: str) -> Dict[str, Any]:
    pref = str(args.get("preferred_time") or "").strip().lower()
    if not snapshot.slots:
        return {"ok": False, "tool": "check_slot", "error": "no_slots_configured", "state": draft.state,
                "next_step": "Tell the caller bookings are handled by the owner.",
                "suggested_reply": "Maaf kijiye, abhi slot booking available nahi hai."}
    avail = [s for s in snapshot.slots if s.available]

    def _opts(slots: Iterable[Any]) -> List[Dict[str, Any]]:
        return [{"slot_label": s.slot_label, "remaining": s.capacity - s.booked_count} for s in slots]

    def _reply(slots: List[Any]) -> str:
        return ("Available slots: " + ", ".join(s.slot_label for s in slots[:3]) + ". Kaunsa chahiye?") if slots \
            else "Maaf kijiye, abhi koi slot khaali nahi hai."

    if draft.state == FSMState.COMMITTED:
        reset_for_new_order(draft)
    scored = sorted(((max(fuzz.WRatio(pref, s.slot_label.lower()), fuzz.partial_ratio(pref, s.slot_label.lower())), s)
                     for s in snapshot.slots), key=lambda t: t[0], reverse=True) if pref else []
    base = {"tool": "check_slot", "state": draft.state}
    if not scored or scored[0][0] < SLOT_MATCH_MIN_SCORE:
        return {**base, "ok": False, "status": "NO_MATCH", "options": _opts(avail[:5]),
                "next_step": "Offer the available slots.", "suggested_reply": _reply(avail)}
    top_score, top = scored[0]
    if not top.available:
        return {**base, "ok": False, "status": "SLOT_FULL", "options": _opts(avail[:5]),
                "next_step": "That slot is full. Offer the alternatives.", "suggested_reply": _reply(avail)}
    if len(scored) > 1 and scored[1][1].available and scored[1][0] >= top_score - SLOT_AMBIGUITY_MARGIN:
        close = [s for sc, s in scored[:3] if s.available and sc >= top_score - SLOT_AMBIGUITY_MARGIN]
        return {**base, "ok": False, "status": "AMBIGUOUS", "options": _opts(close),
                "next_step": "Ask which of these slots the caller means.", "suggested_reply": _reply(close)}
    draft.slot_id, draft.slot_label = top.id, top.slot_label
    draft.confirmation_prompted = False
    _advance_state(draft, snapshot, business_type)
    if draft.state == FSMState.AWAITING_CONFIRM:
        draft.readback_pending = True
    return {**base, "state": draft.state, "ok": True, "status": "SLOT_SELECTED", "slot": top.slot_label,
            "draft": draft_summary_dict(draft), "next_step": _next_step(draft, business_type),
            "suggested_reply": f"{top.slot_label} ka slot mil gaya. Aapka naam bata dijiye?"}


def apply_commit_result(draft: SessionDraft, result: Any, snapshot: AgentCatalogSnapshot) -> Dict[str, Any]:
    """Maps an order_commit.CommitResult back onto the draft/FSM and builds the tool output."""
    status = result.status
    base: Dict[str, Any] = {"tool": "commit_order", "status": status}
    if status == "COMMITTED":
        draft.state = FSMState.COMMITTED
        draft.last_committed_order_code = result.order_code
        draft.commit_seq += 1
        draft.confirmation_prompted = False
        draft.readback_pending = False
        code_clean = str(result.order_code or "").lstrip("#")
        return {**base, "ok": True, "order_code": result.order_code, "verified_total": fmt_money(result.verified_total),
                "state": draft.state, "next_step": "Give the order code and thank the caller. Do not add anything.",
                "suggested_reply": f"Aapka order confirm ho gaya. Order code #{code_clean}, total ₹{fmt_money(result.verified_total)}. Dhanyavaad!"}
    if status == "STOCK_CHANGED":
        gone = {o["item_id"] for o in result.out_of_stock}
        names = [l.name for l in draft.items if l.item_id in gone] or [o.get("name", "item") for o in result.out_of_stock]
        draft.items = [l for l in draft.items if l.item_id not in gone]
        draft.confirmation_prompted = False
        draft.readback_pending = False
        draft.state = FSMState.COLLECTING_ITEMS if draft.has_content() else FSMState.BROWSING
        alts = [a["name"] for a in result.alternatives]
        tail = f" {' ya '.join(alts[:3])} le sakte hain?" if alts else ""
        return {**base, "ok": False, "removed_unavailable": names, "alternatives": alts, "state": draft.state,
                "draft": draft_summary_dict(draft),
                "next_step": "Tell the caller the item just went out of stock and offer alternatives. The order is NOT placed.",
                "suggested_reply": f"Maaf kijiye, {', '.join(names)} abhi khatam ho gaya.{tail}"}
    if status == "PRICE_CHANGED":
        for upd in result.refreshed_prices:
            for l in draft.items:
                if l.item_id == upd["item_id"] and (l.variant_label or "") == (upd.get("variant") or ""):
                    l.unit_price = upd["unit_price"]
        draft.state = FSMState.AWAITING_CONFIRM
        draft.confirmation_prompted = False
        draft.readback_pending = True
        return {**base, "ok": False, "state": draft.state, "draft": draft_summary_dict(draft),
                "next_step": "Prices were just updated. Read back the NEW total and ask for confirmation again. The order is NOT placed.",
                "suggested_reply": f"Prices update ho gaye hain. {build_readback(draft)}"}
    if status == "SLOT_TAKEN":
        draft.slot_id, draft.slot_label = None, None
        draft.confirmation_prompted = False
        draft.readback_pending = False
        draft.state = FSMState.COLLECTING_ITEMS if draft.has_content() else FSMState.BROWSING
        slots = [s["slot_label"] for s in result.next_slots]
        tail = f" Available: {', '.join(slots)}. Kaunsa chahiye?" if slots else ""
        return {**base, "ok": False, "next_slots": result.next_slots, "state": draft.state,
                "next_step": "The slot was just taken. Offer the next slots. The booking is NOT confirmed.",
                "suggested_reply": f"Maaf kijiye, wo slot abhi book ho gaya.{tail}"}
    return {**base, "ok": False, "state": draft.state,
            "next_step": "Do NOT claim the order was placed. Apologise and offer a callback.",
            "suggested_reply": "Maaf kijiye, order abhi save nahi ho paya. Main owner se callback arrange karwa deti hu."}


async def _tool_commit(args: Dict[str, Any], draft: SessionDraft, snapshot: AgentCatalogSnapshot,
                       business_type: str, commit_fn: Optional[CommitFn]) -> ToolExecution:
    confirmed = _coerce_bool(args.get("user_explicitly_confirmed"))
    if refresh_prices(draft, snapshot):
        return ToolExecution({"ok": False, "tool": "commit_order", "status": "BLOCKED", "reason": "prices_updated",
                              "state": draft.state, "draft": draft_summary_dict(draft),
                              "next_step": "Prices changed. Read back the new total and ask again.",
                              "suggested_reply": build_readback(draft)})
    ok, reason = can_commit(draft, business_type, confirmed)
    if not ok:
        if reason == "confirmation_not_prompted":
            draft.readback_pending = True
        steps = {
            "confirmation_not_prompted": "Read back the items and the verified total, then ask the caller to confirm.",
            "user_not_confirmed": "The caller has not clearly said yes. Ask again; do not commit.",
            "missing_customer_details": "Ask for the caller's name first.",
            "missing_slot": "Ask which time slot the caller wants.",
            "empty_draft": "Nothing to order yet.",
        }
        return ToolExecution({"ok": False, "tool": "commit_order", "status": "BLOCKED", "reason": reason,
                              "state": draft.state, "next_step": steps.get(reason, "Do not commit."),
                              "suggested_reply": build_readback(draft) if draft.has_content() else "Kya order karna chahenge?"})

    # Write-through cache check: a dashboard stock toggle is visible here with 0ms stale window.
    oos = [l for l in draft.items if (snapshot.item_by_id(l.item_id) is not None
                                      and not snapshot.item_by_id(l.item_id).in_stock)]
    if oos:
        cats = {snapshot.item_by_id(l.item_id).category for l in oos}
        alts = [{"item_id": i.id, "name": i.name} for i in snapshot.items
                if i.in_stock and i.category in cats and i.id not in {l.item_id for l in oos}][:3]
        fake = type("R", (), {"status": "STOCK_CHANGED", "alternatives": alts, "next_slots": [],
                              "out_of_stock": [{"item_id": l.item_id, "name": l.name} for l in oos]})()
        return ToolExecution(apply_commit_result(draft, fake, snapshot))

    if commit_fn is None:
        return ToolExecution({"ok": False, "tool": "commit_order", "status": "ERROR", "state": draft.state,
                              "next_step": "Commit engine unavailable.", "suggested_reply": "Maaf kijiye, thodi der baad try karte hain."})
    try:
        result = await commit_fn(draft)
    except Exception:  # noqa: BLE001
        logger.exception("commit_fn raised")
        return ToolExecution({"ok": False, "tool": "commit_order", "status": "ERROR", "state": draft.state,
                              "next_step": "Do NOT claim the order was placed.",
                              "suggested_reply": "Maaf kijiye, order abhi save nahi ho paya. Main owner se callback arrange karwa deti hu."})
    return ToolExecution(apply_commit_result(draft, result, snapshot), commit_result=result)


async def _tool_check_order_status(
    args: Dict[str, Any],
    draft: SessionDraft,
    status_fn: Optional[StatusFn],
) -> ToolExecution:
    if status_fn is None:
        return ToolExecution({
            "ok": False, "tool": "check_order_status", "error": "status_lookup_unavailable",
            "state": draft.state,
            "suggested_reply": "Maaf kijiye, abhi order status check karne ki suvidha uplabdh nahi hai.",
        })
    order_code = (args.get("order_code") or "").strip().upper() or None
    phone_raw = (args.get("customer_phone") or draft.customer_phone or "").strip() or None
    phone = normalize_phone_digits(phone_raw) if phone_raw else None
    name = (args.get("customer_name") or draft.customer_name or "").strip() or None
    try:
        res = await status_fn(order_code, phone, name)
    except Exception:  # noqa: BLE001
        logger.exception("status_fn raised")
        return ToolExecution({
            "ok": False, "tool": "check_order_status", "error": "status_lookup_failed",
            "state": draft.state,
            "suggested_reply": "Maaf kijiye, order status abhi check nahi ho paya. Thodi der baad try karein.",
        })
    orders = res.get("orders") or []
    if res.get("verification_required"):
        return ToolExecution({
            "ok": True, "tool": "check_order_status", "found": False, "verification_required": True, "orders": [],
            "state": draft.state,
            "suggested_reply": "Order verify karne ke liye apna order code ya poora 10-digit mobile number aur naam dono bata dijiye?",
        })
    if not orders:
        return ToolExecution({
            "ok": True, "tool": "check_order_status", "found": False, "orders": [],
            "state": draft.state,
            "suggested_reply": "Is code ya number se koi order nahi mila. Kya aap apna order code ya phone number confirm kar sakte hain?",
        })
    top = orders[0]
    code = top.get("public_code", "")
    st = top.get("status", "")
    tot = top.get("verified_total", "0")
    return ToolExecution({
        "ok": True, "tool": "check_order_status", "found": True, "orders": orders,
        "state": draft.state,
        "suggested_reply": f"Aapka order {code} abhi '{st}' status par hai, total ₹{tot} hai.",
    })


async def execute_tool(
    name: str,
    arguments: Dict[str, Any],
    draft: SessionDraft,
    snapshot: AgentCatalogSnapshot,
    business_type: str = "order",
    commit_fn: Optional[CommitFn] = None,
    *,
    status_fn: Optional[StatusFn] = None,
    parse_error: bool = False,
    user_message: Optional[str] = None,
) -> ToolExecution:
    allowed = tool_names_for_state(draft.state, business_type)
    if draft.state != FSMState.COMMITTED:
        allowed = allowed | {"set_customer_details", "set_cart_items", "set_item_quantity"}
    else:
        allowed = allowed | {"set_cart_items"}
    if name not in allowed:
        return ToolExecution({"ok": False, "error": "tool_not_available_in_state", "tool": name,
                              "state": draft.state, "allowed_tools": sorted(allowed),
                              "next_step": _next_step(draft, business_type), "suggested_reply": ""})
    if parse_error:
        return ToolExecution({"ok": False, "error": "malformed_arguments", "tool": name, "state": draft.state,
                              "next_step": "Retry the call with valid JSON arguments or just answer the caller.",
                              "suggested_reply": ""})
    args = arguments if isinstance(arguments, dict) else {}
    if name == "update_draft":
        return ToolExecution(_tool_update_draft(args, draft, snapshot, business_type, user_message=user_message))
    if name == "set_cart_items":
        return ToolExecution(_tool_set_cart_items(args, draft, snapshot, business_type, user_message=user_message))
    if name == "set_item_quantity":
        return ToolExecution(_tool_set_item_quantity(args, draft, snapshot, business_type, user_message=user_message))
    if name == "set_customer_details":
        return ToolExecution(_tool_set_details(args, draft, snapshot, business_type))
    if name == "check_slot":
        return ToolExecution(_tool_check_slot(args, draft, snapshot, business_type))
    if name == "check_order_status":
        return await _tool_check_order_status(args, draft, status_fn)
    if name == "commit_order":
        return await _tool_commit(args, draft, snapshot, business_type, commit_fn)
    return ToolExecution({"ok": False, "error": "unknown_tool", "tool": name, "suggested_reply": ""})


# ----------------------------------------------------------------------------
# Prompt + turn loop
# ----------------------------------------------------------------------------

_STATE_GUIDE = {
    FSMState.BROWSING: "The caller is browsing. Help them select items from the menu first. NEVER guess Full/Half if not stated. If they give their name or phone early, call set_customer_details to save it. When they pick items, call update_draft (or set_cart_items if replacing).",
    FSMState.COLLECTING_ITEMS: "Collecting items. If the caller corrects/replaces/narrows items ('nahi bas X', 'sirf X', 'bas 1 half', 'X hata do'), ALWAYS call set_cart_items with the exact final items. Never recite the full menu on cart edits. If they give name/phone, call set_customer_details.",
    FSMState.COLLECTING_DETAILS: "Items are set. Get the caller's name via set_customer_details (or call set_cart_items if they want to change items).",
    FSMState.AWAITING_CONFIRM: "Read the order back with the verified total and get a clear yes before commit_order. If caller agrees (haan/yes/confirm/हाँ/ठीक है), call commit_order(user_explicitly_confirmed=true). If they change items, use set_cart_items.",
    FSMState.COMMITTED: "Order placed. A new item request starts a new order.",
}


def _format_rag_menu_and_policies(
    snapshot: AgentCatalogSnapshot,
    draft: SessionDraft,
    user_message: str = "",
    rag_context: Optional[knowledge_rag.RetrievedKnowledge] = None,
    max_chars: int = 1800,
) -> Tuple[str, str]:
    """
    ONE unified Hybrid RAG retrieval path for ALL catalog sizes (<40 and >40 items).
    Never uses a <=40 prompt-only bypass.
    """
    cart_names = " ".join(i.name for i in draft.items) if draft.items else ""
    query = f"{user_message} {cart_names}".strip() or "menu price service policy"
    if rag_context is None:
        chunks = knowledge_rag.ensure_snapshot_indexed(snapshot)
        rag_context = knowledge_rag.retrieve_from_chunks(chunks, query, top_items=12, top_policies=4)

    item_lines: List[str] = []
    for ch in rag_context.items:
        item_lines.append(f"- {ch.content}")
    menu_block = "\n".join(item_lines)[:max_chars]

    pol_lines: List[str] = []
    for ch in rag_context.policies:
        pol_lines.append(f"- {ch.content}")
    pol_block = "\n".join(pol_lines)[:1200]
    return menu_block, pol_block


def _cart_and_customer_blocks(draft: SessionDraft) -> Tuple[str, str]:
    cur = draft_summary_dict(draft)
    if cur["items"]:
        cart_lines = [
            f"- {i['qty']}x {i['name']}" + (f" ({i['variant']})" if i["variant"] else "") + f" = ₹{i['line_total']}"
            for i in cur["items"]
        ]
        cart_block = "\n".join(cart_lines) + f"\nVerified Total: ₹{cur['total']}"
    else:
        cart_block = "(empty)\nVerified Total: ₹0"
    cust_block = f"name={draft.customer_name or 'MISSING'} | phone={draft.customer_phone or 'MISSING'}"
    return cart_block, cust_block


def build_fsm_system_prompt(
    base_prompt: str,
    snapshot: AgentCatalogSnapshot,
    draft: SessionDraft,
    business_type: str,
    *,
    user_message: str = "",
    rag_context: Optional[knowledge_rag.RetrievedKnowledge] = None,
) -> str:
    parts = [
        base_prompt,
        "\n\n[ORDER ENGINE RULES]\n"
        "- Never calculate totals or quote prices that are not in MENU or a tool result. NEVER do your own mental arithmetic—copy Verified Total verbatim.\n"
        "- Every order change goes through a tool. Never say an order is placed until commit_order returns COMMITTED.\n"
        "- VARIANT RULE: If an item has multiple variants (e.g. Full / Half) and the caller did NOT explicitly state which variant they want, NEVER guess or default to Full/Half. Leave variant/variant_hint empty so the tool asks the caller.\n"
        "- CORRECTION RULE: Whenever the caller corrects, replaces, or narrows their order (e.g. 'nahi bas X', 'sirf X kar do', 'bas 1 half', 'X hata do', 'X nahi Y'), ALWAYS call `set_cart_items` with the EXACT final list of items the caller wants (replacing the cart atomically). NEVER call `update_draft(add_items=...)` on a correction turn.\n"
        "- CHECKOUT TIMING RULE: Do NOT ask for the caller's name or phone while they are still adding/editing items (keep done_adding=false until they explicitly say 'confirm kar do', 'bas itna hi', 'aur kuch nahi'). During item collection, ask 'Aur kuch add karna hai, ya order confirm karein?'. Once checkout intent arrives, ask in one shot for missing name + 10-digit phone; NEVER re-ask fields already shown in [CUSTOMER_DETAILS].\n"
        "- NO MENU SPAM: NEVER list or recite the full menu unless the caller explicitly asks for the menu ('menu kya hai', 'kya kya milta hai'). On cart edits/corrections, state ONLY the updated cart with explicit quantities + exact ₹ total + next short question.\n"
        "- COMPOUND TURNS: If the caller combines an order change with a policy/discount question (e.g. 'chaas hatao aur discount de do'), execute the tool AND politely answer the policy question (e.g. fixed prices, no discount) in the same reply.\n"
        "- Keep replies to 1-2 short spoken Hinglish sentences.",
    ]
    menu_block, pol_block = _format_rag_menu_and_policies(
        snapshot, draft, user_message=user_message, rag_context=rag_context
    )
    if menu_block:
        parts.append("\n\n[MENU]\n" + menu_block)
    if pol_block:
        parts.append("\n\n[POLICIES & FAQ]\n" + pol_block)
    if business_type == "appointment" and snapshot.slots:
        free = [s.slot_label for s in snapshot.slots if s.available][:8]
        parts.append("\n\n[SLOTS AVAILABLE]\n" + (", ".join(free) or "none"))
    cart_block, cust_block = _cart_and_customer_blocks(draft)
    cur = draft_summary_dict(draft)
    parts.append(f"\n\n[CURRENT_CART]\n{cart_block}")
    parts.append(f"\n\n[CUSTOMER_DETAILS]\n{cust_block}")
    parts.append(f"\n\n[CURRENT STATE]\nstate={draft.state}; verified_total=₹{cur['total']}"
                 f"\nGuide: {_STATE_GUIDE[draft.state]}")
    return "".join(parts)


@dataclass
class FSMTurnResult:
    reply: str
    tools_called: List[Dict[str, Any]] = field(default_factory=list)
    llm_ms: int = 0
    tool_ms: int = 0
    provider: str = ""
    model: str = ""
    committed: Any = None  # order_commit.CommitResult if a commit happened this turn
    hops: int = 0


def _hop2_phrasing_directive(draft: SessionDraft, business_type: str) -> Dict[str, str]:
    cart_block, cust_block = _cart_and_customer_blocks(draft)
    return {
        "role": "system",
        "content": (
            f"[CURRENT_CART]\n{cart_block}\n[CUSTOMER_DETAILS]\n{cust_block}\n"
            f"State={draft.state}. Next step: {_next_step(draft, business_type)} "
            "Respond in 1-2 short spoken Hinglish sentences using exact quantities and the exact Verified Total above "
            "(NEVER invent or recalculate totals). NEVER recite the full menu. "
            "If the caller also asked a discount/policy question, answer it politely in this same reply."
        ),
    }


async def run_fsm_turn(
    *,
    messages: List[Dict[str, Any]],
    draft: SessionDraft,
    snapshot: AgentCatalogSnapshot,
    business_type: str,
    commit_fn: Optional[CommitFn] = None,
    status_fn: Optional[StatusFn] = None,
    max_tool_hops: int = MAX_TOOL_HOPS,
) -> FSMTurnResult:
    """LLM <-> tool loop, at most `max_tool_hops` LLM calls. If a later hop fails (after tools already ran,
    possibly including a commit) the deterministic `suggested_reply` is spoken instead of raising."""
    convo = list(messages)
    latest_user_msg = next(
        (m["content"] for m in reversed(convo) if m.get("role") == "user" and isinstance(m.get("content"), str)),
        None,
    )
    out = FSMTurnResult(reply="")
    suggestions: List[str] = []
    reply: Optional[str] = None

    def _ready_for_deterministic_commit() -> bool:
        if draft.state != FSMState.AWAITING_CONFIRM or not draft.confirmation_prompted:
            return False
        if not draft.items or not draft.customer_name.strip():
            return False
        if len(normalize_phone_digits(draft.customer_phone)) != 10:
            return False
        return bool(latest_user_msg and _is_pure_affirmative(latest_user_msg))

    if _ready_for_deterministic_commit():
        draft.customer_phone = normalize_phone_digits(draft.customer_phone)
        t0 = time.perf_counter()
        ex = await execute_tool(
            "commit_order",
            {"user_explicitly_confirmed": True},
            draft,
            snapshot,
            business_type,
            commit_fn,
            user_message=latest_user_msg,
        )
        out.tool_ms += int((time.perf_counter() - t0) * 1000)
        if ex.commit_result is not None:
            out.committed = ex.commit_result
        out.provider = "deterministic-fsm"
        out.model = "commit-fastpath"
        out.tools_called.append({
            "name": "commit_order",
            "hop": 0,
            "ok": bool(ex.payload.get("ok")),
            "status": ex.payload.get("status") or ex.payload.get("error"),
        })
        sug = ex.payload.get("suggested_reply") or "Aapka order confirm ho gaya. Dhanyavaad!"
        out.reply = enforce_verified_cart_total(
            sug, draft, cart_mutated=False, user_message=latest_user_msg
        )
        return out

    for hop in range(max_tool_hops):
        # On Hop 2 (final hop) after tools already ran on Hop 1, pass tools=[] and live cart/customer state.
        if hop == max_tool_hops - 1 and out.tools_called:
            tools = []
            hop_convo = convo + [_hop2_phrasing_directive(draft, business_type)]
        else:
            tools = list(tools_for_state(draft.state, business_type))
            for extra in (_SET_CART_ITEMS_TOOL, _SET_ITEM_QUANTITY_TOOL):
                if extra not in tools:
                    tools.append(extra)
            if _SET_DETAILS_TOOL not in tools and draft.state != FSMState.COMMITTED:
                tools.append(_SET_DETAILS_TOOL)
            hop_convo = convo
        try:
            res = await llm_router.chat_with_tools(hop_convo, tools, max_tokens=300, temperature=0.3)
        except llm_router.LLMRouterError:
            if hop == 0:
                raise
            break
        out.hops += 1
        out.llm_ms += res.latency_ms
        out.provider, out.model = res.provider, res.model

        if not res.tool_calls:
            reply = res.text
            break

        convo.append(res.assistant_message())
        for call in res.tool_calls:
            t0 = time.perf_counter()
            ex = await execute_tool(call.name, call.arguments, draft, snapshot, business_type, commit_fn,
                                    status_fn=status_fn, parse_error=call.parse_error, user_message=latest_user_msg)
            out.tool_ms += int((time.perf_counter() - t0) * 1000)
            if ex.commit_result is not None:
                out.committed = ex.commit_result
            sug = ex.payload.get("suggested_reply")
            if sug:
                suggestions.append(sug)
            out.tools_called.append({"name": call.name, "hop": hop, "ok": bool(ex.payload.get("ok")),
                                     "status": ex.payload.get("status") or ex.payload.get("error")})
            convo.append({"role": "tool", "tool_call_id": call.id,
                          "content": json.dumps(ex.payload, ensure_ascii=False, default=str)})

        if out.committed is not None and draft.state == FSMState.COMMITTED:
            reply = suggestions[-1] if suggestions else None
            break

    cart_mutated = any(
        tc["name"] in ("update_draft", "set_cart_items", "set_item_quantity") and tc["ok"]
        for tc in out.tools_called
    )
    if (
        draft.state == FSMState.COLLECTING_ITEMS
        and latest_user_msg is not None
        and _has_checkout_intent(latest_user_msg)
        and draft.has_content()
        and not cart_mutated
        and not out.committed
    ):
        _advance_state(draft, snapshot, business_type, done_adding=True, user_message=latest_user_msg)

    if not cart_mutated and not out.committed and _ready_for_deterministic_commit():
        draft.customer_phone = normalize_phone_digits(draft.customer_phone)
        t0 = time.perf_counter()
        ex = await execute_tool(
            "commit_order",
            {"user_explicitly_confirmed": True},
            draft,
            snapshot,
            business_type,
            commit_fn,
            user_message=latest_user_msg,
        )
        out.tool_ms += int((time.perf_counter() - t0) * 1000)
        if ex.commit_result is not None:
            out.committed = ex.commit_result
        out.tools_called.append({
            "name": "commit_order",
            "hop": out.hops,
            "ok": bool(ex.payload.get("ok")),
            "status": ex.payload.get("status") or ex.payload.get("error"),
        })
        if ex.payload.get("suggested_reply"):
            reply = ex.payload["suggested_reply"]

    if not reply:
        reply = suggestions[-1] if suggestions else "Ji, kahiye, main kaise madad kar sakti hu?"
    out.reply = enforce_verified_cart_total(
        reply, draft, cart_mutated=cart_mutated, user_message=latest_user_msg
    )
    return out
