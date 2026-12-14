"""
Write-through, in-process RAM cache for one agent's verified catalog + service slots.

The live voice turn (`/api/voice/turn`) must NEVER hit Neon to resolve an item mention --
a single Render instance (`--workers 1`) keeps this cache in plain module-level dicts, so a
hit is a dict lookup (<1ms), and a miss is the only path that touches the database.

`patch_item_stock` is the write-through half: a dashboard toggle ("mark Mutton Biryani out
of stock") calls it right after its own DB write, so the very next voice turn -- even one
already in flight -- sees the new state with a 0ms stale window, instead of waiting up to
TTL seconds for the cache to naturally expire.
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, Callable, Dict, List, Optional, Set

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.models import AgentPolicy, CatalogItem, ServiceSlot

CACHE_TTL_SECONDS = 300.0


@dataclass
class CatalogItemSnapshot:
    id: str
    name: str
    category: str
    price: Decimal
    in_stock: bool
    variants: List[Dict[str, Any]] = field(default_factory=list)
    aliases: List[str] = field(default_factory=list)


@dataclass
class ServiceSlotSnapshot:
    id: str
    slot_label: str
    capacity: int
    booked_count: int
    is_active: bool

    @property
    def available(self) -> bool:
        return self.is_active and self.booked_count < self.capacity


@dataclass
class AgentCatalogSnapshot:
    agent_id: str
    items: List[CatalogItemSnapshot] = field(default_factory=list)
    slots: List[ServiceSlotSnapshot] = field(default_factory=list)
    allowed_prices: Set[Decimal] = field(default_factory=set)
    active_discount_allowed: bool = False
    loaded_at: float = field(default_factory=time.monotonic)

    def item_by_id(self, item_id: str) -> Optional[CatalogItemSnapshot]:
        return next((i for i in self.items if i.id == item_id), None)


# Module-level RAM cache. Safe for a single-process (`--workers 1`) deployment; each
# worker would otherwise need its own copy anyway, since this is intentionally not Redis.
_CACHE: Dict[str, AgentCatalogSnapshot] = {}


def _is_fresh(snapshot: AgentCatalogSnapshot) -> bool:
    return (time.monotonic() - snapshot.loaded_at) < CACHE_TTL_SECONDS


async def _load_from_db(db: AsyncSession, agent_id: str) -> AgentCatalogSnapshot:
    item_rows = (await db.execute(
        select(CatalogItem).where(CatalogItem.agent_id == agent_id)
    )).scalars().all()
    slot_rows = (await db.execute(
        select(ServiceSlot).where(ServiceSlot.agent_id == agent_id, ServiceSlot.is_active.is_(True))
    )).scalars().all()
    policy_rows = (await db.execute(
        select(AgentPolicy).where(
            AgentPolicy.agent_id == agent_id,
            AgentPolicy.is_active.is_(True),
            AgentPolicy.category == "pricing",
        )
    )).scalars().all()

    items = [
        CatalogItemSnapshot(
            id=row.id, name=row.name, category=row.category or "", price=Decimal(str(row.price)),
            in_stock=bool(row.in_stock), variants=list(row.variants or []), aliases=list(row.aliases or []),
        )
        for row in item_rows
    ]
    slots = [
        ServiceSlotSnapshot(
            id=row.id, slot_label=row.slot_label, capacity=row.capacity,
            booked_count=row.booked_count, is_active=row.is_active,
        )
        for row in slot_rows
    ]
    allowed_prices: Set[Decimal] = set()
    for item in items:
        allowed_prices.add(item.price)
        for variant in item.variants:
            try:
                allowed_prices.add(Decimal(str(variant["price"])))
            except (KeyError, TypeError, ValueError):
                continue

    active_discount_allowed = any(
        "discount" in (p.rule_text or "").lower() and "allow" in (p.rule_text or "").lower()
        for p in policy_rows
    )

    return AgentCatalogSnapshot(
        agent_id=agent_id, items=items, slots=slots, allowed_prices=allowed_prices,
        active_discount_allowed=active_discount_allowed, loaded_at=time.monotonic(),
    )


async def get_agent_snapshot(db: AsyncSession, agent_id: str) -> AgentCatalogSnapshot:
    """Lazy-loads from Neon on a cold/expired cache; otherwise a <1ms RAM hit."""
    cached = _CACHE.get(agent_id)
    if cached is not None and _is_fresh(cached):
        return cached
    snapshot = await _load_from_db(db, agent_id)
    _CACHE[agent_id] = snapshot
    return snapshot


_META_INVALIDATORS: List[Callable[[str], None]] = []


def register_meta_invalidator(fn: Callable[[str], None]) -> None:
    if fn not in _META_INVALIDATORS:
        _META_INVALIDATORS.append(fn)


def invalidate_agent(agent_id: str) -> None:
    """Drops the cached snapshot; the next get_agent_snapshot() call reloads from Neon."""
    _CACHE.pop(agent_id, None)
    for fn in _META_INVALIDATORS:
        try:
            fn(agent_id)
        except Exception:  # noqa: BLE001
            pass


def patch_item_stock(agent_id: str, item_id: str, in_stock: bool) -> bool:
    """Write-through RAM mutation for a mid-call dashboard stock toggle. Returns True if an
    already-cached snapshot was patched, False if there was nothing cached to patch (the
    next get_agent_snapshot() call will simply load the already-correct DB state)."""
    snapshot = _CACHE.get(agent_id)
    if snapshot is None:
        return False
    item = snapshot.item_by_id(item_id)
    if item is None:
        return False
    item.in_stock = in_stock
    return True


def _seed_cache_for_tests(snapshot: AgentCatalogSnapshot) -> None:
    """Test-only helper: pre-populates the RAM cache without touching a real database."""
    _CACHE[snapshot.agent_id] = snapshot


def _clear_cache_for_tests() -> None:
    _CACHE.clear()
