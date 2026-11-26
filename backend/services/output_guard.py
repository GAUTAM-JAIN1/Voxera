"""
Phase 1B: whitelist output guard (pure Python, <1ms, ZERO LLM calls).

Runs on every spoken reply right before it is returned / sent to TTS:
  1. prompt-leak + <think> strip/block
  2. unauthorized discount / freebie guard (unless the agent's pricing policy explicitly allows discounts)
  3. smart whitelist price guard: a currency amount is only flagged if it is NOT a catalog price, a draft
     unit price / line total / running subtotal / verified total. Valid item prices next to a larger cart
     total are never false-positived.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import List, Optional, Set

from backend.services.catalog_cache import AgentCatalogSnapshot
from backend.services.order_fsm import SessionDraft, fmt_money

_CENTS = Decimal("0.01")

FALLBACK_LEAK = "Maaf kijiye, main sirf aapke order ya booking mein madad kar sakti hu. Aap kya lena chahenge?"
FALLBACK_EMPTY = "Ji, kahiye, main kaise madad kar sakti hu?"

_THINK_RE = re.compile(r"<think>.*?</think>|<think>.*", re.DOTALL | re.IGNORECASE)
_LEAK_RE = re.compile(
    r"LIVE\s+PHONE\s+CALL(?:\s+(?:DIRECTIVE|RULES?))?|SYSTEM\s*PROMPT|agent_policies|\|\|\s*CONFIRM"
    r"|HARD\s+BOUNDARIES|AUTO-PATCHED\s+GUARDRAILS|ORDER\s+ENGINE\s+RULES|\[CURRENT\s+STATE\]|\[MENU\]"
    r"|<function|tool_call",
    re.IGNORECASE,
)

_DISCOUNT_RE = re.compile(
    r"\d+(?:\.\d+)?\s*%\s*(?:off|discount|chh?oot|kam|less|cashback)"
    r"|(?:discount|off)\s*(?:of)?\s*\d+(?:\.\d+)?\s*%"
    r"|\bdiscount\b|\bmuft\b|\bfree\s+(?:mein|me|delivery|drink|dessert|item|starter)\b"
    r"|\bfree\s+of\s+charge\b|\bcomplimentary\b|\bchh?oot\b"
    r"|(?:rupees?|rupaye|rs\.?|₹)\s*\d[\d,]*\s*off\b|\d[\d,]*\s*(?:rupees?|rupaye|rs\.?|₹)\s*off\b",
    re.IGNORECASE,
)
_NEGATION_RE = re.compile(r"\b(?:nahi|nahin|nhi|nahee|not|no|cannot|can't|cant|never|unable|mana)\b", re.IGNORECASE)
_SENT_SPLIT_RE = re.compile(r"(?<=[.!?।])\s+")

_NUM = r"(\d[\d,]*(?:\.\d{1,2})?)"
_PRICE_PATTERNS = [
    re.compile(r"(?:₹|\brs\.?|\binr)\s*" + _NUM, re.IGNORECASE),
    re.compile(_NUM + r"\s*(?:rupees?|rupaye|rupay|rs\b\.?|₹|/-)", re.IGNORECASE),
    re.compile(r"\b(?:total|kul|bill)\s*(?:amount|price|rakam)?\s*(?:is|hai|=|:|of)?\s*" + _NUM
               + r"(?!\s*(?:items?|pcs|pieces|log|people|persons?|plates?|%))", re.IGNORECASE),
]


@dataclass
class GuardResult:
    safe_text: str
    triggered: bool = False
    reason: Optional[str] = None


def _q(value: Decimal) -> Decimal:
    return value.quantize(_CENTS)


def extract_amounts(text: str) -> List[Decimal]:
    found: List[Decimal] = []
    for pat in _PRICE_PATTERNS:
        for m in pat.finditer(text):
            raw = m.group(1).replace(",", "").rstrip(".")
            try:
                val = _q(Decimal(raw))
            except InvalidOperation:
                continue
            if val > 0 and val not in found:
                found.append(val)
    return found


def _whitelist(snapshot: AgentCatalogSnapshot, draft: Optional[SessionDraft]) -> Set[Decimal]:
    wl: Set[Decimal] = {_q(Decimal(str(p))) for p in snapshot.allowed_prices}
    if draft is not None and draft.items:
        running = Decimal("0")
        for line in draft.items:
            wl.add(_q(Decimal(line.unit_price)))
            wl.add(_q(line.line_total))
            running += line.line_total
            wl.add(_q(running))
        wl.add(_q(draft.verified_total))
    return wl


def _discount_fallback(draft: Optional[SessionDraft]) -> str:
    base = "Maaf kijiye, humare rates fixed hain, koi discount ya free offer nahi hai."
    if draft is not None and draft.items:
        return f"{base} Aapka verified total ₹{fmt_money(draft.verified_total)} hai. Aage badhein?"
    return f"{base} Kya main aapka order le lu?"


def _price_fallback(draft: Optional[SessionDraft]) -> str:
    if draft is not None and draft.items:
        return (f"Aapka verified total ₹{fmt_money(draft.verified_total)} hai. "
                "Aur kuch add karna hai ya order confirm kar dun?")
    return "Maaf kijiye, main sahi price confirm karke batati hu. Aap kaunsa item lena chahenge?"


def validate_spoken_reply(reply_text: str, snapshot: AgentCatalogSnapshot,
                          draft: Optional[SessionDraft]) -> GuardResult:
    reasons: List[str] = []
    text = reply_text or ""

    # 1. <think> strip + prompt-leak block
    stripped = _THINK_RE.sub("", text).strip()
    if stripped != text.strip():
        reasons.append("think_block")
    text = stripped
    if _LEAK_RE.search(text):
        return GuardResult(FALLBACK_LEAK, True, ",".join(reasons + ["prompt_leak"]))
    if not text:
        return GuardResult(FALLBACK_EMPTY, True, ",".join(reasons + ["empty_reply"]))

    # 2. unauthorized discounts / freebies (negated refusals like "discount nahi de sakti" are fine)
    if not snapshot.active_discount_allowed:
        for sentence in _SENT_SPLIT_RE.split(text):
            if _DISCOUNT_RE.search(sentence) and not _NEGATION_RE.search(sentence):
                return GuardResult(_discount_fallback(draft), True, ",".join(reasons + ["unauthorized_discount"]))

    # 3. whitelist price guard (skipped when there is nothing to verify against)
    wl = _whitelist(snapshot, draft)
    if wl:
        bad = [a for a in extract_amounts(text) if a not in wl]
        if bad:
            return GuardResult(_price_fallback(draft), True, ",".join(reasons + ["price_not_whitelisted"]))

    return GuardResult(text, bool(reasons), ",".join(reasons) or None)
