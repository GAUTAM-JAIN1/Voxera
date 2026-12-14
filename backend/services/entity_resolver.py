"""
Deterministic RapidFuzz entity resolver (<1ms, ZERO LLM calls).

Resolves a caller's spoken mention of a catalog item ("mujhe thanda chahiye", "muton
briyani", "cold drink") against the agent's cached catalog snapshot, with an explicit,
auditable scoring rule rather than an LLM guess. Every branch is pure and synchronous so
it can run inline in the voice turn hot path.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, Dict, List, Optional

from rapidfuzz import fuzz

from backend.services.catalog_cache import AgentCatalogSnapshot, CatalogItemSnapshot

# ----------------------------------------------------------------------------
# Tunables (named, not magic numbers, so Phase 1B can reuse/adjust them)
# ----------------------------------------------------------------------------

AUTO_MATCH_MIN_SCORE = 82
AUTO_MATCH_MIN_MARGIN = 10
EXACT_MATCH_SCORE = 95
AMBIGUOUS_FLOOR_SCORE = 60
CATEGORY_MATCH_MIN_SCORE = 78
VARIANT_HINT_MIN_SCORE = 70
MAX_ESCALATE_ATTEMPTS = 2
MAX_CANDIDATES = 3

_STOPWORDS = {
    "mujhe", "mujhay", "hume", "humein", "chahiye", "chahie", "do", "dedo", "de", "dena",
    "deejiye", "dijiye", "ek", "please", "plz", "ji", "hai", "haina", "kya", "milega",
    "milegi", "mil", "sakta", "sakti", "hoga", "hogi", "the", "a", "an", "i", "want",
    "need", "give", "me", "some", "please", "bhi", "aur", "toh", "to", "hata", "hatao",
    "hatana", "hatado", "nikal", "nikalo", "cancel", "remove", "drop",
}

# Common Whisper STT phonetic misspellings & Devanagari script transliterations (multi-domain)
_PHONETIC_OR_DEVANAGARI_MAP = {
    # Coke / Cold drink Whisper misspellings & Devanagari
    "कोक": "coke",
    "kok": "coke",
    "cock": "coke",
    "koke": "coke",
    "koc": "coke",
    "कोल्ड": "cold",
    "ड्रिंक": "drink",
    "पेप्सी": "pepsi",
    # Food items
    "बिरयानी": "biryani",
    "चिकन": "chicken",
    "मटन": "mutton",
    "पनीर": "paneer",
    "रोटी": "roti",
    "नान": "naan",
    "दाल": "dal",
    "चावल": "rice",
    "पानी": "water",
    "बटर": "butter",
    "मसाला": "masala",
    "टिक्का": "tikka",
    "कबाब": "kebab",
    "हाफ": "half",
    "फुल": "full",
    # Clinic / Healthcare
    "डॉक्टर": "doctor",
    "अपॉइंटमेंट": "appointment",
    "चेकअप": "checkup",
    "दवाई": "medicine",
    "टेस्ट": "test",
    "ब्लड": "blood",
    "एक्सरे": "xray",
    "डेंटल": "dental",
    "दांत": "tooth",
    "बुखार": "fever",
    "कंसल्टेशन": "consultation",
    "फीस": "fee",
    # Salon / Grooming
    "हेयरकट": "haircut",
    "बाल": "hair",
    "कटिंग": "cutting",
    "शेव": "shave",
    "फेशियल": "facial",
    "मसाज": "massage",
    "मेनिक्योर": "manicure",
    "पेडीक्योर": "pedicure",
    "बियर्ड": "beard",
    "स्पा": "spa",
    "कलर": "color",
    # Bike / Auto Repair
    "सर्विस": "service",
    "बाइक": "bike",
    "स्कूटर": "scooter",
    "कार": "car",
    "ऑयल": "oil",
    "चेंज": "change",
    "ब्रेक": "brake",
    "टायर": "tyre",
    "पंचर": "puncture",
    "बैटरी": "battery",
    "इंजन": "engine",
    "चेन": "chain",
    "वॉश": "wash",
    "रिपेयर": "repair",
    # General / Retail / Order Status
    "ऑर्डर": "order",
    "स्टेटस": "status",
    "बुकिंग": "booking",
    "कैंसिल": "cancel",
    "प्राइस": "price",
    "रेट": "rate",
    "बिल": "bill",
    "डिलीवरी": "delivery",
    "पाइप": "pipe",
    "नल": "tap",
}


class ResolutionStatus:
    MATCHED = "MATCHED"
    AMBIGUOUS = "AMBIGUOUS"
    NEEDS_VARIANT = "NEEDS_VARIANT"
    OUT_OF_STOCK = "OUT_OF_STOCK"
    NO_MATCH = "NO_MATCH"
    ESCALATE_EXIT = "ESCALATE_EXIT"


@dataclass
class ResolutionResult:
    status: str
    item: Optional[CatalogItemSnapshot] = None
    variant: Optional[Dict[str, Any]] = None
    candidates: List[CatalogItemSnapshot] = field(default_factory=list)
    alternatives: List[CatalogItemSnapshot] = field(default_factory=list)
    confidence: float = 0.0
    message: str = ""


@dataclass
class DraftLine:
    name: str
    unit_price: Decimal
    qty: int
    line_total: Decimal
    variant_label: Optional[str] = None


@dataclass
class DraftSummary:
    lines: List[DraftLine] = field(default_factory=list)
    subtotal: Decimal = Decimal("0.00")
    total: Decimal = Decimal("0.00")


# ----------------------------------------------------------------------------
# Normalization
# ----------------------------------------------------------------------------

_PUNCT_RE = re.compile(r"[^\w\s]", re.UNICODE)
_WS_RE = re.compile(r"\s+")


def normalize_mention(raw: str) -> str:
    """Lowercases, strips punctuation, normalizes phonetic/Devanagari menu terms,
    drops common Hinglish filler words, and crudely singularizes plurals.
    Never raises; worst case returns a lowercased/trimmed string."""
    text = (raw or "").lower()
    # Replace known Devanagari and phonetic misspellings before punctuation stripping
    for k, v in _PHONETIC_OR_DEVANAGARI_MAP.items():
        text = text.replace(k, f" {v} ")
    text = _PUNCT_RE.sub(" ", text)
    tokens = _WS_RE.split(text.strip())
    tokens = [t for t in tokens if t]
    filtered = [t for t in tokens if t not in _STOPWORDS]
    if filtered:
        tokens = filtered
    singular = [t[:-1] if len(t) > 3 and t.endswith("s") and not t.endswith("ss") else t for t in tokens]
    return " ".join(singular)


def _identity_score(query_norm: str, item: CatalogItemSnapshot) -> float:
    """Best score against the item's OWN identity (name + aliases) only -- deliberately
    excludes category, so one item's generic category field can never masquerade as a
    competing match for a different item that was matched specifically by name/alias."""
    best_score = fuzz.WRatio(query_norm, item.name.lower())
    for alias in item.aliases:
        score = fuzz.WRatio(query_norm, alias.lower())
        if score > best_score:
            best_score = score
    return best_score


def _score_item(query_norm: str, item: CatalogItemSnapshot) -> "tuple[float, str]":
    """Returns (best_score, field_that_matched) across name, aliases and category."""
    best_score = fuzz.WRatio(query_norm, item.name.lower())
    best_field = "name"
    for alias in item.aliases:
        score = fuzz.WRatio(query_norm, alias.lower())
        if score > best_score:
            best_score, best_field = score, "alias"
    if item.category:
        cat_score = fuzz.token_set_ratio(query_norm, item.category.lower())
        if cat_score > best_score:
            best_score, best_field = cat_score, "category"
    return best_score, best_field


# ----------------------------------------------------------------------------
# Resolver
# ----------------------------------------------------------------------------


def resolve_item_mention(
    raw_query: str,
    variant_hint: Optional[str],
    snapshot: AgentCatalogSnapshot,
    prior_attempts: int = 0,
) -> ResolutionResult:
    query_norm = normalize_mention(raw_query)

    if not snapshot.items or not query_norm:
        return _maybe_escalate(ResolutionResult(status=ResolutionStatus.NO_MATCH, message="Empty catalog or query."),
                                prior_attempts)

    scored = [(item, *_score_item(query_norm, item)) for item in snapshot.items]
    scored.sort(key=lambda t: t[1], reverse=True)

    top_item, top_score, top_field = scored[0]
    if top_field == "category":
        # Category-driven top match: a plain combined second-best is fine here, there's no
        # "incidental category coincidence" risk since the winner itself IS the category hit.
        second_score = scored[1][1] if len(scored) > 1 else 0.0
    else:
        # Identity-driven top match (name/alias): the second-best must ALSO be an identity
        # match. Otherwise some unrelated item's generic category field tying/scoring high
        # against the query (e.g. two dishes sharing a "Biryani" category) would falsely
        # block an otherwise unambiguous exact name/alias match from auto-resolving.
        second_score = max(
            (_identity_score(query_norm, it) for it in snapshot.items if it.id != top_item.id),
            default=0.0,
        )

    # --- Step 3: category-level ambiguity (e.g. "cold drink"/"beverages" matching several
    # Beverages). Only applies when the BEST overall match is the category field itself --
    # if some item matches specifically by its own name/alias, that specific identity wins
    # even though its category field also happens to score well against the query.
    if top_field == "category":
        category_hits = [(it, sc) for it, sc, ft in scored if ft == "category" and sc >= CATEGORY_MATCH_MIN_SCORE]
        same_category = [it for it, _sc in category_hits if it.category == top_item.category]
        if len(same_category) >= 2:
            ordered = sorted(same_category, key=lambda it: next(sc for i2, sc, _ in scored if i2 is it), reverse=True)
            return _maybe_escalate(ResolutionResult(
                status=ResolutionStatus.AMBIGUOUS,
                candidates=ordered[:MAX_CANDIDATES],
                confidence=top_score / 100.0,
                message=f"'{raw_query}' matches multiple items in category '{top_item.category}'.",
            ), prior_attempts)

    # --- Step 5: margin check ---
    # An "exact" top score only bypasses the margin requirement if it is NOT tied with
    # another item's exact score -- two items both hitting 100 (e.g. the same generic
    # alias on two different drinks) is exactly the ambiguous case step 3 exists for.
    is_exact = top_score >= EXACT_MATCH_SCORE and second_score < EXACT_MATCH_SCORE
    is_confident = top_score >= AUTO_MATCH_MIN_SCORE and (top_score - second_score) >= AUTO_MATCH_MIN_MARGIN
    if not (is_exact or is_confident):
        if top_score < AMBIGUOUS_FLOOR_SCORE:
            return _maybe_escalate(
                ResolutionResult(status=ResolutionStatus.NO_MATCH, confidence=top_score / 100.0,
                                  message=f"No catalog item close enough to '{raw_query}'."),
                prior_attempts,
            )
        candidates = [it for it, _sc, _ft in scored[:MAX_CANDIDATES]]
        return _maybe_escalate(
            ResolutionResult(status=ResolutionStatus.AMBIGUOUS, candidates=candidates, confidence=top_score / 100.0,
                              message=f"'{raw_query}' is ambiguous between {len(candidates)} items."),
            prior_attempts,
        )

    # --- Step 4: variant enforcement (never guess Half vs Full) ---
    chosen_variant: Optional[Dict[str, Any]] = None
    if top_item.variants:
        hint_norm = normalize_mention(variant_hint) if variant_hint else ""
        if not hint_norm:
            return _maybe_escalate(
                ResolutionResult(status=ResolutionStatus.NEEDS_VARIANT, item=top_item, candidates=[top_item],
                                  confidence=top_score / 100.0,
                                  message=f"'{top_item.name}' needs a variant: "
                                          + ", ".join(f"{v['label']} ₹{v['price']}" for v in top_item.variants)),
                prior_attempts,
            )
        variant_scores = [(v, fuzz.WRatio(hint_norm, str(v.get("label", "")).lower())) for v in top_item.variants]
        best_variant, v_score = max(variant_scores, key=lambda pair: pair[1])
        if v_score < VARIANT_HINT_MIN_SCORE:
            return _maybe_escalate(
                ResolutionResult(status=ResolutionStatus.NEEDS_VARIANT, item=top_item, candidates=[top_item],
                                  confidence=top_score / 100.0,
                                  message=f"Variant hint '{variant_hint}' unclear for '{top_item.name}'."),
                prior_attempts,
            )
        chosen_variant = best_variant

    # --- Step 6: out-of-stock check ---
    if not top_item.in_stock:
        alternatives = [
            it for it, _sc, _ft in scored
            if it.id != top_item.id and it.category == top_item.category and it.in_stock
        ][:MAX_CANDIDATES]
        return ResolutionResult(
            status=ResolutionStatus.OUT_OF_STOCK, item=top_item, alternatives=alternatives,
            confidence=top_score / 100.0, message=f"'{top_item.name}' is currently out of stock.",
        )

    return ResolutionResult(
        status=ResolutionStatus.MATCHED, item=top_item, variant=chosen_variant, confidence=top_score / 100.0,
    )


def _maybe_escalate(result: ResolutionResult, prior_attempts: int) -> ResolutionResult:
    """Step 7: breaks infinite clarification loops once the caller has already failed to
    resolve this mention MAX_ESCALATE_ATTEMPTS times."""
    if prior_attempts >= MAX_ESCALATE_ATTEMPTS and result.status in (
        ResolutionStatus.AMBIGUOUS, ResolutionStatus.NEEDS_VARIANT, ResolutionStatus.NO_MATCH,
    ):
        result.status = ResolutionStatus.ESCALATE_EXIT
    return result


# ----------------------------------------------------------------------------
# Step 8: deterministic Decimal calculator
# ----------------------------------------------------------------------------

_CENTS = Decimal("0.01")


def compute_verified_draft(resolved_items: List[Dict[str, Any]]) -> DraftSummary:
    """`resolved_items`: [{"item": CatalogItemSnapshot, "variant": dict | None, "qty": int}, ...]
    Raises ValueError on a non-positive or non-integer quantity -- callers must catch this
    and re-prompt rather than silently dropping or clamping the line."""
    lines: List[DraftLine] = []
    subtotal = Decimal("0.00")

    for entry in resolved_items:
        item: CatalogItemSnapshot = entry["item"]
        variant: Optional[Dict[str, Any]] = entry.get("variant")
        qty = entry["qty"]
        if not isinstance(qty, int) or isinstance(qty, bool) or qty <= 0:
            raise ValueError(f"Invalid quantity for '{item.name}': {qty!r} (must be a positive integer)")

        unit_price = Decimal(str(variant["price"])) if variant else item.price
        line_total = (unit_price * qty).quantize(_CENTS)
        lines.append(DraftLine(
            name=item.name, unit_price=unit_price, qty=qty, line_total=line_total,
            variant_label=variant["label"] if variant else None,
        ))
        subtotal += line_total

    subtotal = subtotal.quantize(_CENTS)
    return DraftSummary(lines=lines, subtotal=subtotal, total=subtotal)
