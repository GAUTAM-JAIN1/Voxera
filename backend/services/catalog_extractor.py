"""
Build-time catalog & alias extractor.

Runs ONCE when a business owner submits their requirements + optional catalog text at
agent-build time (reusing the existing BUILDER_AND_JUDGE LLM profile from llm_router.py).
The output is strictly validated with Pydantic before anything touches Neon, and a fully
deterministic, zero-LLM fallback parser guarantees the build can never crash even if every
provider is down or the model returns garbage.

Nothing here is called during a live voice turn -- that path only ever reads from
catalog_cache.py, never from here or from an LLM.
"""
from __future__ import annotations

import logging
import re
from decimal import Decimal, InvalidOperation
from typing import Any, Dict, List, Literal, Optional

from pydantic import BaseModel, Field, ValidationError, field_validator
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.models import Agent, AgentPolicy, CatalogItem, ServiceSlot
from backend.services import knowledge_rag
from backend.services.llm_router import BUILDER_AND_JUDGE, LLMRouterError, chat_json

logger = logging.getLogger("voxera.catalog_extractor")

BusinessType = Literal["order", "appointment", "general"]
PolicyLayer = Literal["data", "policy", "safety"]
PolicyCategory = Literal["pricing", "refund", "tone", "escalation", "general"]

MAX_ALIASES_PER_ITEM = 6
MIN_ALIASES_PER_ITEM = 3


# ----------------------------------------------------------------------------
# Pydantic contract
# ----------------------------------------------------------------------------


class VariantSpec(BaseModel):
    label: str = Field(..., min_length=1, max_length=60)
    price: Decimal = Field(..., ge=0)

    @field_validator("price", mode="before")
    @classmethod
    def _coerce_price(cls, v: Any) -> Any:
        return _coerce_decimal(v)


class CatalogItemSpec(BaseModel):
    name: str = Field(..., min_length=1, max_length=200)
    category: str = ""
    price: Decimal = Field(..., ge=0)
    in_stock: bool = True
    variants: List[VariantSpec] = Field(default_factory=list)
    aliases: List[str] = Field(default_factory=list)

    @field_validator("price", mode="before")
    @classmethod
    def _coerce_price(cls, v: Any) -> Any:
        return _coerce_decimal(v)

    @field_validator("aliases")
    @classmethod
    def _dedupe_aliases(cls, v: List[str]) -> List[str]:
        out: List[str] = []
        for a in v:
            a = (a or "").strip().lower()
            if a and a not in out:
                out.append(a)
        return out[:MAX_ALIASES_PER_ITEM]


class ServiceSlotSpec(BaseModel):
    slot_label: str = Field(..., min_length=1, max_length=120)
    capacity: int = Field(default=1, ge=1, le=1000)


class PolicySpec(BaseModel):
    layer: PolicyLayer = "policy"
    category: PolicyCategory = "general"
    rule_text: str = Field(..., min_length=1, max_length=500)
    priority: int = 0


class ExtractedCatalogSpec(BaseModel):
    business_type: BusinessType = "general"
    catalog_items: List[CatalogItemSpec] = Field(default_factory=list)
    service_slots: List[ServiceSlotSpec] = Field(default_factory=list)
    initial_policies: List[PolicySpec] = Field(default_factory=list)


def _coerce_decimal(v: Any) -> Any:
    if isinstance(v, Decimal):
        return v
    if isinstance(v, (int, float)):
        return Decimal(str(v))
    if isinstance(v, str):
        cleaned = re.sub(r"[^\d.]", "", v)
        return cleaned or "0"
    return v


# ----------------------------------------------------------------------------
# LLM extraction prompt
# ----------------------------------------------------------------------------

CATALOG_EXTRACTOR_SYSTEM_PROMPT = """You extract a structured catalog from a business owner's description and an \
optional price list, for ANY kind of business (restaurant, bike service, salon, clinic, retail shop, etc). \
Infer business_type: "order" if customers order physical items/food, "appointment" if they book a time slot \
(salon, clinic, repair bay), otherwise "general".
For every catalog item, include 3 to 6 realistic Indian Hinglish/colloquial aliases customers would actually say \
on a phone call (e.g. "thanda", "cold drink", "coke" for Coca-Cola; "mutton" for Mutton Biryani). Include explicit \
variants (e.g. Half/Full, Small/Large) ONLY if the source text actually distinguishes them with separate prices.
Reply with ONLY one JSON object, no markdown, no commentary, with exactly these keys:
{
  "business_type": "order" | "appointment" | "general",
  "catalog_items": [{"name": str, "category": str, "price": number, "in_stock": true,
                      "variants": [{"label": str, "price": number}], "aliases": [str, ...]}],
  "service_slots": [{"slot_label": str, "capacity": number}],
  "initial_policies": [{"layer": "data"|"policy"|"safety", "category": "pricing"|"refund"|"tone"|"escalation"|"general",
                         "rule_text": str, "priority": number}]
}
Only include service_slots for appointment-style businesses. Only include prices that are explicitly given or \
directly inferable from the source text -- never invent a price."""


async def extract_catalog_spec(
    raw_requirements: str,
    catalog_text: str = "",
    *,
    business_type_hint: Optional[str] = None,
) -> ExtractedCatalogSpec:
    """Never raises. Always returns a valid ExtractedCatalogSpec, falling back to a
    deterministic key-value parser (0 LLM calls) if the model is unavailable or returns
    something that doesn't validate."""
    user_prompt = (
        f"Business type hint (may be wrong, verify against the text): {business_type_hint or '(none)'}\n\n"
        f"OWNER DESCRIPTION:\n{(raw_requirements or '')[:6000]}\n\n"
        f"CATALOG / PRICE LIST:\n{(catalog_text or '')[:50000] or '(none uploaded)'}"
    )
    try:
        raw = await chat_json(
            BUILDER_AND_JUDGE,
            [{"role": "system", "content": CATALOG_EXTRACTOR_SYSTEM_PROMPT},
             {"role": "user", "content": user_prompt}],
            expect=dict, temperature=0.1, max_tokens=4000, timeout=45.0,
        )
        return ExtractedCatalogSpec.model_validate(raw)
    except (LLMRouterError, ValidationError, ValueError) as exc:
        logger.warning("catalog extraction LLM/validation failed (%s); using deterministic fallback.",
                        type(exc).__name__)
    except Exception as exc:  # noqa: BLE001 -- extraction must never crash a build
        logger.warning("catalog extraction failed unexpectedly (%s); using deterministic fallback.",
                        type(exc).__name__)

    return fallback_parse_catalog(catalog_text or raw_requirements or "", business_type_hint)


# ----------------------------------------------------------------------------
# Deterministic fallback parser (0 LLM calls, never raises)
# ----------------------------------------------------------------------------

# "Item name - Rs 450" / "Item name: 450" / "Item name Rs. 450" / "Item name ₹450"
# Name may not contain digits, so it can never swallow part of the price during matching.
_LINE_RE = re.compile(
    r"^\s*(?P<name>[A-Za-z][A-Za-z&/'.\- ]{0,79}?)\s*[:\-]?\s*"
    r"(?:Rs\.?|INR|₹)\s*(?P<price>\d[\d,]*(?:\.\d{1,2})?)\s*(?:/-)?\s*$"
    r"|^\s*(?P<name2>[A-Za-z][A-Za-z&/'.\- ]{0,79}?)\s*:\s*"
    r"(?P<price2>\d[\d,]*(?:\.\d{1,2})?)\s*(?:/-)?\s*$",
    re.IGNORECASE,
)


def _simple_aliases(name: str) -> List[str]:
    """No LLM available: derive a couple of cheap, deterministic aliases (lowercased name
    and its individual significant words) rather than leaving aliases empty."""
    lowered = name.strip().lower()
    words = [w for w in re.split(r"\s+", lowered) if len(w) > 2]
    out = [lowered] + words
    seen: List[str] = []
    for a in out:
        if a and a not in seen:
            seen.append(a)
    return seen[:MAX_ALIASES_PER_ITEM]


def fallback_parse_catalog(text: str, business_type_hint: Optional[str] = None) -> ExtractedCatalogSpec:
    """Parses plain `Item - Rs 450` style lines. Returns an empty-but-valid spec (never
    raises) if nothing matches."""
    items: List[CatalogItemSpec] = []
    for line in (text or "").splitlines():
        line = line.strip().strip(",;")
        if not line:
            continue
        m = _LINE_RE.match(line)
        if not m:
            continue
        name = (m.group("name") or m.group("name2") or "").strip(" -:")
        price_raw = (m.group("price") or m.group("price2") or "").replace(",", "")
        try:
            price = Decimal(price_raw)
        except InvalidOperation:
            continue
        if not name or price < 0:
            continue
        try:
            items.append(CatalogItemSpec(
                name=name[:200], category="", price=price, in_stock=True,
                variants=[], aliases=_simple_aliases(name),
            ))
        except ValidationError:
            continue

    bt = business_type_hint if business_type_hint in ("order", "appointment", "general") else "general"
    return ExtractedCatalogSpec(business_type=bt, catalog_items=items, service_slots=[], initial_policies=[])


# ----------------------------------------------------------------------------
# Persistence
# ----------------------------------------------------------------------------


async def persist_extracted_catalog(
    db: AsyncSession,
    agent_id: str,
    owner_id: str,
    spec: ExtractedCatalogSpec,
    knowledge_docs: Optional[List[Dict[str, str]]] = None,
) -> Dict[str, int]:
    """Upserts catalog_items / service_slots / agent_policies for one agent. Idempotent:
    a re-run (e.g. agent rebuild) updates existing rows by (agent_id, name) / version
    rather than duplicating them. Always scopes every row by BOTH agent_id and owner_id."""
    item_count = 0
    existing_items = (await db.execute(
        select(CatalogItem).where(CatalogItem.agent_id == agent_id)
    )).scalars().all()
    existing_by_name = {i.name: i for i in existing_items}

    for item_spec in spec.catalog_items:
        variants = [v.model_dump() for v in item_spec.variants]
        for v in variants:
            v["price"] = float(v["price"])
        existing = existing_by_name.get(item_spec.name)
        if existing is not None:
            existing.category = item_spec.category
            existing.price = item_spec.price
            existing.in_stock = item_spec.in_stock
            existing.variants = variants
            existing.aliases = item_spec.aliases
        else:
            db.add(CatalogItem(
                agent_id=agent_id, owner_id=owner_id, name=item_spec.name, category=item_spec.category,
                price=item_spec.price, in_stock=item_spec.in_stock, variants=variants, aliases=item_spec.aliases,
            ))
        item_count += 1

    slot_count = 0
    for slot_spec in spec.service_slots:
        db.add(ServiceSlot(
            agent_id=agent_id, owner_id=owner_id, slot_label=slot_spec.slot_label,
            capacity=slot_spec.capacity, booked_count=0, is_active=True,
        ))
        slot_count += 1

    policy_count = 0
    for policy_spec in spec.initial_policies:
        db.add(AgentPolicy(
            agent_id=agent_id, owner_id=owner_id, version=1, layer=policy_spec.layer,
            category=policy_spec.category, rule_text=policy_spec.rule_text,
            priority=policy_spec.priority, is_active=True,
        ))
        policy_count += 1

    agent = (await db.execute(select(Agent).where(Agent.id == agent_id))).scalar_one_or_none()
    if agent is not None:
        agent.business_type = spec.business_type

    await db.flush()

    all_items = (await db.execute(select(CatalogItem).where(CatalogItem.agent_id == agent_id))).scalars().all()
    all_policies = (await db.execute(
        select(AgentPolicy).where(AgentPolicy.agent_id == agent_id, AgentPolicy.is_active.is_(True))
    )).scalars().all()
    docs_to_index: List[Dict[str, str]] = list(knowledge_docs or [])
    if not docs_to_index and agent is not None:
        spec_docs = (agent.compiled_spec or {}).get("knowledge_docs") if isinstance(agent.compiled_spec, dict) else None
        if isinstance(spec_docs, list):
            docs_to_index = [d for d in spec_docs if isinstance(d, dict)]
        elif (agent.catalog_text or "").strip():
            docs_to_index = [{"filename": agent.catalog_filename or "uploaded_knowledge", "doc_type": "document", "content": agent.catalog_text}]

    chunk_count = await knowledge_rag.index_agent_knowledge(
        db, agent_id, owner_id, all_items, all_policies, docs_to_index
    )
    return {
        "catalog_items": item_count,
        "service_slots": slot_count,
        "agent_policies": policy_count,
        "knowledge_chunks": chunk_count,
    }
