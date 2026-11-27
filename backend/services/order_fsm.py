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

import json
import logging
import re
import time
from collections import OrderedDict
from dataclasses import asdict, dataclass, field, fields as dc_fields
from decimal import Decimal
from typing import Any, Awaitable, Callable, Dict, Iterable, List, Optional, Tuple

from rapidfuzz import fuzz

from backend.config import settings
from backend.services import llm_router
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
                    redis_url.strip(), decode_responses=True, socket_timeout=2.0,
                    socket_connect_timeout=2.0, health_check_interval=30,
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
            await self._redis.set(self.key(agent_id, session_id), payload, ex=self.ttl)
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
                payload = await self._redis.get(key)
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
    "Add or remove items in the caller's order. Use the caller's own words for raw_name. Never include prices.",
    {
        "add_items": {"type": "array", "items": {"type": "object", "properties": {
            "raw_name": {"type": "string", "description": "item as the caller said it"},
            "variant_hint": {"type": "string", "description": "Half/Full/Small/Large etc, only if the caller said it"},
            "qty": {"type": "integer", "description": "quantity, default 1"},
        }, "required": ["raw_name"]}},
        "remove_items": {"type": "array", "items": {"type": "string"}},
        "done_adding": {"type": "boolean", "description": "true only when the caller says that is everything"},
    },
)
_CHECK_SLOT_TOOL = _tool(
    "check_slot", "Check/select an appointment time slot for the caller.",
    {"preferred_time": {"type": "string", "description": "the time the caller asked for"}},
    ["preferred_time"],
)
_SET_DETAILS_TOOL = _tool(
    "set_customer_details", "Save the caller's name (and phone only if they offered it).",
    {"name": {"type": "string"}, "phone": {"type": "string", "description": "optional"}}, ["name"],
)
_COMMIT_TOOL = _tool(
    "commit_order",
    "Place the order. Call ONLY after you read the total back and the caller clearly said yes.",
    {"user_explicitly_confirmed": {"type": "boolean"}}, ["user_explicitly_confirmed"],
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
    return tools


def tool_names_for_state(state: str, business_type: str = "order") -> set:
    return {t["function"]["name"] for t in tools_for_state(state, business_type)}


# ----------------------------------------------------------------------------
# Helpers
# ----------------------------------------------------------------------------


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
        return value.strip().lower() in ("true", "yes", "haan", "1")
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


def _advance_state(draft: SessionDraft, snapshot: AgentCatalogSnapshot, business_type: str,
                   *, done_adding: bool = False, clean: bool = True) -> None:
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
    auto_ready = (business_type == "appointment" and bool(draft.slot_id)
                  and (bool(draft.items) or not snapshot.items))
    if draft.state == FSMState.COLLECTING_ITEMS and clean and (done_adding or auto_ready):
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


@dataclass
class ToolExecution:
    payload: Dict[str, Any]
    commit_result: Any = None


def _next_step(draft: SessionDraft, business_type: str) -> str:
    s = draft.state
    if s == FSMState.COLLECTING_ITEMS:
        return ("Confirm what was added using the verified prices. Ask if they want anything else. When the caller "
                "says that is all, call update_draft with done_adding=true.")
    if s == FSMState.COLLECTING_DETAILS:
        if business_type == "appointment" and not draft.slot_id:
            return "Ask which time slot the caller wants, then call check_slot."
        return "Ask for the caller's name (phone is optional), then call set_customer_details."
    if s == FSMState.AWAITING_CONFIRM:
        return (f"Read back the items and the verified total Rs {fmt_money(draft.verified_total)} and ask the caller "
                "to confirm. Do NOT call commit_order in this same turn.")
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
        return "Theek hai. Order ke liye aapka naam bata dijiye?"
    if added:
        what = ", ".join(f"{a['qty']} {a['name']}" for a in added)
        return f"{what} add kar diya, abhi tak total ₹{fmt_money(draft.verified_total)}. Aur kuch chahiye?"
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


def _tool_update_draft(args: Dict[str, Any], draft: SessionDraft, snapshot: AgentCatalogSnapshot,
                       business_type: str) -> Dict[str, Any]:
    # Persist customer name and phone if caller volunteered details early in update_draft
    in_name = args.get("name") or args.get("customer_name")
    if in_name:
        clean_n = re.sub(r"\s+", " ", str(in_name)).strip()[:160]
        if len(clean_n) >= 2 and clean_n.lower() not in {"unknown", "none", "null", "customer", "n/a"}:
            draft.customer_name = clean_n
    in_phone = args.get("phone") or args.get("customer_phone") or args.get("phone_optional")
    if in_phone:
        clean_p = re.sub(r"\D", "", str(in_phone))
        if clean_p.startswith("91") and len(clean_p) == 12:
            clean_p = clean_p[2:]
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
        hint = str(entry.get("variant_hint") or "").strip()
        variant_hint = None if hint.lower() in ("", "none", "null", "n/a") else hint
        qty, qty_err = _coerce_qty(entry.get("qty", 1))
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
    _advance_state(draft, snapshot, business_type, done_adding=done_adding, clean=not issues)

    payload: Dict[str, Any] = {
        "ok": (not issues) or bool(added or removed), "tool": "update_draft",
        "added": added, "removed": removed, "not_in_draft": not_found, "issues": issues,
        "draft": draft_summary_dict(draft), "state": draft.state,
        "next_step": _next_step(draft, business_type),
        "suggested_reply": _suggest_update(added, issues, draft),
    }
    if any(i["status"] == "ESCALATE_EXIT" for i in issues):
        payload["escalate"] = True
        payload["next_step"] = "Apologise and offer an owner callback. Do not keep asking the same question."
    return payload


def _tool_set_details(args: Dict[str, Any], draft: SessionDraft, snapshot: AgentCatalogSnapshot,
                      business_type: str) -> Dict[str, Any]:
    name = re.sub(r"\s+", " ", str(args.get("name") or "")).strip()[:160]
    if len(name) < 2 or name.lower() in {"unknown", "none", "null", "customer", "n/a"}:
        return {"ok": False, "tool": "set_customer_details", "error": "name_required", "state": draft.state,
                "next_step": "Ask the caller for their name.", "suggested_reply": "Aapka naam kya hai?"}
    digits = re.sub(r"\D", "", str(args.get("phone") or args.get("phone_optional") or ""))
    if digits.startswith("91") and len(digits) == 12:
        digits = digits[2:]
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
        return {**base, "ok": True, "order_code": result.order_code, "verified_total": fmt_money(result.verified_total),
                "state": draft.state, "next_step": "Give the order code and thank the caller. Do not add anything.",
                "suggested_reply": f"Aapka order confirm ho gaya. Order code {result.order_code}, total ₹{fmt_money(result.verified_total)}. Dhanyavaad!"}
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


async def execute_tool(
    name: str,
    arguments: Dict[str, Any],
    draft: SessionDraft,
    snapshot: AgentCatalogSnapshot,
    business_type: str = "order",
    commit_fn: Optional[CommitFn] = None,
    *,
    parse_error: bool = False,
) -> ToolExecution:
    allowed = tool_names_for_state(draft.state, business_type)
    if name == "set_customer_details" and draft.state != FSMState.COMMITTED:
        allowed = allowed | {"set_customer_details"}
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
        return ToolExecution(_tool_update_draft(args, draft, snapshot, business_type))
    if name == "set_customer_details":
        return ToolExecution(_tool_set_details(args, draft, snapshot, business_type))
    if name == "check_slot":
        return ToolExecution(_tool_check_slot(args, draft, snapshot, business_type))
    if name == "commit_order":
        return await _tool_commit(args, draft, snapshot, business_type, commit_fn)
    return ToolExecution({"ok": False, "error": "unknown_tool", "tool": name, "suggested_reply": ""})


# ----------------------------------------------------------------------------
# Prompt + turn loop
# ----------------------------------------------------------------------------

_STATE_GUIDE = {
    FSMState.BROWSING: "The caller is browsing. Help them select items from the menu first. If they give their name or phone early, call set_customer_details to save it. When they pick items, call update_draft.",
    FSMState.COLLECTING_ITEMS: "Collecting items. Help the caller finalize items first. If they give their name or phone, call set_customer_details. When all items are decided, ask for missing details.",
    FSMState.COLLECTING_DETAILS: "Items are set. Get the caller's name via set_customer_details.",
    FSMState.AWAITING_CONFIRM: "Read the order back with the verified total and get a clear yes before commit_order.",
    FSMState.COMMITTED: "Order placed. A new item request starts a new order.",
}


def _menu_text(snapshot: AgentCatalogSnapshot, limit: int = 40, max_chars: int = 1600) -> str:
    lines: List[str] = []
    for it in sorted(snapshot.items, key=lambda i: (i.category, i.name))[:limit]:
        v = ""
        if it.variants:
            pairs = [str(x.get("label")) + " ₹" + fmt_money(x.get("price", 0)) for x in it.variants]
            v = " (" + " / ".join(pairs) + ")"
        lines.append(f"- {it.name} ₹{fmt_money(it.price)}{v}" + ("" if it.in_stock else " [OUT OF STOCK]"))
    return "\n".join(lines)[:max_chars]


def build_fsm_system_prompt(base_prompt: str, snapshot: AgentCatalogSnapshot, draft: SessionDraft,
                            business_type: str) -> str:
    parts = [
        base_prompt,
        "\n\n[ORDER ENGINE RULES]\n"
        "- Never calculate totals or quote prices that are not in MENU or a tool result.\n"
        "- Every order change goes through a tool. Never say an order is placed until commit_order returns COMMITTED.\n"
        "- For menu or general questions, answer directly without a tool. Keep replies to 1-2 short spoken sentences.",
    ]
    if snapshot.items:
        parts.append("\n\n[MENU]\n" + _menu_text(snapshot))
    if business_type == "appointment" and snapshot.slots:
        free = [s.slot_label for s in snapshot.slots if s.available][:8]
        parts.append("\n\n[SLOTS AVAILABLE]\n" + (", ".join(free) or "none"))
    cur = draft_summary_dict(draft)
    items = "; ".join(f"{i['qty']}x {i['name']}" + (f" {i['variant']}" if i["variant"] else "") for i in cur["items"]) or "empty"
    parts.append(f"\n\n[CURRENT STATE]\nstate={draft.state}; draft={items}; verified_total=₹{cur['total']}"
                 f"; name={'set' if draft.customer_name else 'missing'}\nGuide: {_STATE_GUIDE[draft.state]}")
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


async def run_fsm_turn(
    *,
    messages: List[Dict[str, Any]],
    draft: SessionDraft,
    snapshot: AgentCatalogSnapshot,
    business_type: str,
    commit_fn: Optional[CommitFn] = None,
    max_tool_hops: int = MAX_TOOL_HOPS,
) -> FSMTurnResult:
    """LLM <-> tool loop, at most `max_tool_hops` LLM calls. If a later hop fails (after tools already ran,
    possibly including a commit) the deterministic `suggested_reply` is spoken instead of raising."""
    convo = list(messages)
    out = FSMTurnResult(reply="")
    suggestions: List[str] = []
    reply: Optional[str] = None

    for hop in range(max_tool_hops):
        tools = list(tools_for_state(draft.state, business_type))
        if _SET_DETAILS_TOOL not in tools and draft.state != FSMState.COMMITTED:
            tools.append(_SET_DETAILS_TOOL)
        try:
            res = await llm_router.chat_with_tools(convo, tools, max_tokens=300, temperature=0.3)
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
                                    parse_error=call.parse_error)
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

    if not reply:
        reply = suggestions[-1] if suggestions else "Ji, kahiye, main kaise madad kar sakti hu?"
    out.reply = reply
    return out
