"""
Phase 1B: ACID order/appointment commit engine.

One Neon (PostgreSQL) ACID transaction with PESSIMISTIC row locking (`SELECT ... FOR UPDATE`) -- not 2PC,
not a Saga. Inside a single `BEGIN ... COMMIT`:

  1. idempotency check (sha256 key)  -> replay returns the existing order, 0 duplicate rows
  2. lock CatalogItem rows (ordered by id, deadlock-free) and re-verify stock + FRESH prices
  3. lock the ServiceSlot row, verify capacity, increment booked_count (guarded UPDATE as belt-and-braces)
  4. allocate a unique human-friendly public_code (VX-4092)
  5. insert OrderBooking (status=pending_owner)
  6. insert NotificationOutbox row(s) in the SAME transaction (transactional outbox)
  7. COMMIT

Any early exit (stock changed, slot taken, price changed) rolls the whole transaction back.
SQLite (used by the unit tests) has no row locks, so for that dialect only a per-event-loop asyncio.Lock
emulates the serialisation that FOR UPDATE gives on PostgreSQL.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import secrets
import uuid
import weakref
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any, Dict, List, Optional

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from backend.models import CatalogItem, NotificationOutbox, OrderBooking, ServiceSlot
from backend.services import catalog_cache
from backend.services.order_fsm import SessionDraft

logger = logging.getLogger("voxera.order_commit")

COMMITTED = "COMMITTED"
STOCK_CHANGED = "STOCK_CHANGED"
SLOT_TAKEN = "SLOT_TAKEN"
PRICE_CHANGED = "PRICE_CHANGED"
INVALID = "INVALID"
ERROR = "ERROR"

MAX_COMMIT_ATTEMPTS = 3
_CENTS = Decimal("0.01")


@dataclass
class CommitResult:
    status: str
    message: str = ""
    order_id: Optional[str] = None
    order_code: Optional[str] = None
    verified_total: Decimal = Decimal("0.00")
    items: List[Dict[str, Any]] = field(default_factory=list)
    out_of_stock: List[Dict[str, Any]] = field(default_factory=list)
    alternatives: List[Dict[str, Any]] = field(default_factory=list)
    next_slots: List[Dict[str, Any]] = field(default_factory=list)
    refreshed_prices: List[Dict[str, Any]] = field(default_factory=list)
    resolution_confidence: float = 1.0
    idempotent_replay: bool = False


def commit_result_to_api(result: CommitResult) -> Dict[str, Any]:
    return {"public_code": result.order_code, "verified_total": str(result.verified_total),
            "items": result.items, "status": result.status}


class _Abort(Exception):
    """Internal: unwinds the `db.begin()` context (=> ROLLBACK) carrying a business-level result."""

    def __init__(self, result: CommitResult) -> None:
        super().__init__(result.status)
        self.result = result


# ----------------------------------------------------------------------------
# Idempotency
# ----------------------------------------------------------------------------


def canonical_draft_json(draft: SessionDraft) -> str:
    lines = sorted(
        ({"item_id": i.item_id, "variant": i.variant_label or "", "qty": i.qty} for i in draft.items),
        key=lambda l: (l["item_id"], l["variant"]),
    )
    payload = {
        "seq": draft.commit_seq,  # a 2nd order in the same session gets a new key
        "items": lines,
        "slot_id": draft.slot_id or "",
        "name": draft.customer_name.strip().lower(),
        "phone": re.sub(r"\D", "", draft.customer_phone or ""),
    }
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def compute_idempotency_key(agent_id: str, session_id: str, draft: SessionDraft) -> str:
    return hashlib.sha256(f"{agent_id}:{session_id}:{canonical_draft_json(draft)}".encode("utf-8")).hexdigest()


# ----------------------------------------------------------------------------
# Helpers
# ----------------------------------------------------------------------------

_SQLITE_LOCKS: "weakref.WeakKeyDictionary[Any, asyncio.Lock]" = weakref.WeakKeyDictionary()


def _sqlite_lock() -> asyncio.Lock:
    loop = asyncio.get_running_loop()
    lock = _SQLITE_LOCKS.get(loop)
    if lock is None:
        lock = asyncio.Lock()
        _SQLITE_LOCKS[loop] = lock
    return lock


def _q(value: Any) -> Decimal:
    return Decimal(str(value)).quantize(_CENTS)


def _fresh_unit_price(row: CatalogItem, variant_label: Optional[str]) -> Optional[Decimal]:
    if not variant_label:
        return _q(row.price)
    for v in (row.variants or []):
        if str(v.get("label", "")).lower() == variant_label.lower():
            return _q(v["price"])
    return None  # variant no longer exists


async def _fetch_order(db: AsyncSession, agent_id: str, key: str) -> Optional[OrderBooking]:
    return (await db.execute(
        select(OrderBooking).where(OrderBooking.agent_id == agent_id, OrderBooking.idempotency_key == key)
    )).scalar_one_or_none()


def _result_from_order(order: OrderBooking, *, replay: bool) -> CommitResult:
    return CommitResult(
        status=COMMITTED, order_id=order.id, order_code=order.public_code, verified_total=_q(order.verified_total),
        items=list(order.items_json or []), resolution_confidence=float(order.resolution_confidence or 1),
        idempotent_replay=replay, message="Order already committed (idempotent replay)." if replay else "",
    )


async def _next_slots(db: AsyncSession, agent_id: str, owner_id: str, exclude_id: Optional[str]) -> List[Dict[str, Any]]:
    stmt = select(ServiceSlot).where(
        ServiceSlot.agent_id == agent_id, ServiceSlot.owner_id == owner_id,
        ServiceSlot.is_active.is_(True), ServiceSlot.booked_count < ServiceSlot.capacity,
    ).order_by(ServiceSlot.slot_label).limit(4)
    rows = (await db.execute(stmt)).scalars().all()
    return [{"slot_id": r.id, "slot_label": r.slot_label, "remaining": r.capacity - r.booked_count}
            for r in rows if r.id != exclude_id][:3]


async def _alternatives(db: AsyncSession, agent_id: str, owner_id: str, categories: set, exclude: set) -> List[Dict[str, Any]]:
    stmt = select(CatalogItem).where(CatalogItem.agent_id == agent_id, CatalogItem.owner_id == owner_id,
                                     CatalogItem.in_stock.is_(True))
    if categories:
        stmt = stmt.where(CatalogItem.category.in_(categories))
    rows = (await db.execute(stmt.order_by(CatalogItem.name).limit(8))).scalars().all()
    return [{"item_id": r.id, "name": r.name, "price": str(_q(r.price))} for r in rows if r.id not in exclude][:3]


def _build_outbox_rows(*, agent_id: str, owner_id: str, order_id: str, telegram_chat_id: Optional[str],
                       webhook_url: Optional[str], payload: Dict[str, Any]) -> List[NotificationOutbox]:
    """Owner notification is ALWAYS queued (telegram if configured, else owner dashboard); webhook if configured."""
    rows: List[NotificationOutbox] = []
    if telegram_chat_id:
        rows.append(NotificationOutbox(agent_id=agent_id, owner_id=owner_id, order_id=order_id,
                                       channel="telegram_owner", payload_json={**payload, "chat_id": telegram_chat_id},
                                       status="pending", attempts=0))
    else:
        rows.append(NotificationOutbox(agent_id=agent_id, owner_id=owner_id, order_id=order_id,
                                       channel="owner_dashboard", payload_json=dict(payload),
                                       status="pending", attempts=0))
    if webhook_url:
        rows.append(NotificationOutbox(agent_id=agent_id, owner_id=owner_id, order_id=order_id, channel="webhook",
                                       payload_json={**payload, "url": webhook_url}, status="pending", attempts=0))
    return rows


# ----------------------------------------------------------------------------
# Transaction body
# ----------------------------------------------------------------------------


async def _run_txn(db: AsyncSession, *, agent_id: str, owner_id: str, telegram_chat_id: Optional[str],
                   webhook_url: Optional[str], session_id: str, draft: SessionDraft, key: str) -> CommitResult:
    try:
        async with db.begin():  # BEGIN ... COMMIT (ROLLBACK on any exception, incl. _Abort)
            # 1. idempotency
            existing = await _fetch_order(db, agent_id, key)
            if existing is not None:
                return _result_from_order(existing, replay=True)

            # 2. lock catalog rows in a stable order, re-verify stock + fresh prices
            ids = sorted({i.item_id for i in draft.items})
            rows: Dict[str, CatalogItem] = {}
            if ids:
                res = await db.execute(
                    select(CatalogItem)
                    .where(CatalogItem.id.in_(ids), CatalogItem.agent_id == agent_id, CatalogItem.owner_id == owner_id)
                    .order_by(CatalogItem.id).with_for_update().execution_options(populate_existing=True)
                )
                rows = {r.id: r for r in res.scalars().all()}

            oos: List[Dict[str, Any]] = []
            changed: List[Dict[str, Any]] = []
            verified: List[Dict[str, Any]] = []
            for line in draft.items:
                row = rows.get(line.item_id)
                if row is None or not row.in_stock:
                    oos.append({"item_id": line.item_id, "name": line.name})
                    continue
                unit = _fresh_unit_price(row, line.variant_label)
                if unit is None:
                    oos.append({"item_id": line.item_id, "name": line.name})
                    continue
                if unit != _q(line.unit_price):
                    changed.append({"item_id": line.item_id, "variant": line.variant_label or "",
                                    "unit_price": str(unit)})
                verified.append({"item_id": line.item_id, "name": row.name, "variant": line.variant_label,
                                 "unit_price": str(unit), "qty": line.qty,
                                 "line_total": str((unit * line.qty).quantize(_CENTS))})
            if oos:
                for o in oos:
                    catalog_cache.patch_item_stock(agent_id, o["item_id"], False)
                cats = {rows[o["item_id"]].category for o in oos if o["item_id"] in rows}
                alts = await _alternatives(db, agent_id, owner_id, cats, {o["item_id"] for o in oos})
                raise _Abort(CommitResult(status=STOCK_CHANGED, out_of_stock=oos, alternatives=alts,
                                          message="One or more items went out of stock."))
            if changed:
                catalog_cache.invalidate_agent(agent_id)
                raise _Abort(CommitResult(status=PRICE_CHANGED, refreshed_prices=changed,
                                          message="Prices changed since the caller was quoted."))

            # 3. slot (appointment)
            slot_row: Optional[ServiceSlot] = None
            if draft.slot_id:
                sres = await db.execute(
                    select(ServiceSlot)
                    .where(ServiceSlot.id == draft.slot_id, ServiceSlot.agent_id == agent_id,
                           ServiceSlot.owner_id == owner_id)
                    .with_for_update().execution_options(populate_existing=True)
                )
                slot_row = sres.scalar_one_or_none()
                if slot_row is None or not slot_row.is_active or slot_row.booked_count >= slot_row.capacity:
                    raise _Abort(CommitResult(status=SLOT_TAKEN, message="Slot is full or inactive.",
                                              next_slots=await _next_slots(db, agent_id, owner_id, draft.slot_id)))
                upd = await db.execute(
                    update(ServiceSlot)
                    .where(ServiceSlot.id == slot_row.id, ServiceSlot.is_active.is_(True),
                           ServiceSlot.booked_count < ServiceSlot.capacity)
                    .values(booked_count=ServiceSlot.booked_count + 1)
                    .execution_options(synchronize_session=False)
                )
                if upd.rowcount == 0:
                    raise _Abort(CommitResult(status=SLOT_TAKEN, message="Slot just filled up.",
                                              next_slots=await _next_slots(db, agent_id, owner_id, draft.slot_id)))

            # 4. unique public code
            code: Optional[str] = None
            for i in range(8):
                n = secrets.randbelow(9000) + 1000 if i < 5 else secrets.randbelow(90000) + 10000
                cand = f"VX-{n}"
                taken = (await db.execute(select(OrderBooking.id).where(OrderBooking.public_code == cand))).first()
                if taken is None:
                    code = cand
                    break
            if code is None:
                raise RuntimeError("could not allocate a unique public_code")

            total = sum((Decimal(v["line_total"]) for v in verified), Decimal("0.00")).quantize(_CENTS)
            conf = min((l.confidence for l in draft.items), default=1.0)
            conf_d = max(Decimal("0"), min(Decimal("1"), Decimal(str(conf)))).quantize(Decimal("0.0001"))
            phone = re.sub(r"\D", "", draft.customer_phone or "")[:32] or None

            # 5. order row
            order_id = str(uuid.uuid4())
            db.add(OrderBooking(
                id=order_id, public_code=code, agent_id=agent_id, owner_id=owner_id, session_id=session_id[:80],
                idempotency_key=key, order_type="appointment" if slot_row else "order", items_json=verified,
                verified_total=total, customer_name=draft.customer_name.strip()[:160], customer_phone=phone,
                slot_id=slot_row.id if slot_row else None, status="pending_owner", resolution_confidence=conf_d,
            ))
            await db.flush()

            # 6. outbox rows in the SAME transaction
            event = {
                "event": "appointment.booked" if slot_row else "order.created", "public_code": code,
                "agent_id": agent_id, "order_id": order_id, "order_type": "appointment" if slot_row else "order",
                "items": verified, "verified_total": str(total), "customer_name": draft.customer_name.strip(),
                "customer_phone": phone, "slot_label": slot_row.slot_label if slot_row else None,
                "created_at": datetime.now(timezone.utc).isoformat(),
            }
            for ob in _build_outbox_rows(agent_id=agent_id, owner_id=owner_id, order_id=order_id,
                                         telegram_chat_id=telegram_chat_id, webhook_url=webhook_url, payload=event):
                db.add(ob)
            await db.flush()

            result = CommitResult(status=COMMITTED, order_id=order_id, order_code=code, verified_total=total,
                                  items=verified, resolution_confidence=float(conf_d))
        # 7. COMMIT happened on context exit
        if slot_row is not None:
            catalog_cache.invalidate_agent(agent_id)  # cached booked_count is now stale
        return result
    except _Abort as abort:  # transaction already rolled back by the context manager
        return abort.result


async def commit_order_acid(db: AsyncSession, agent: Any, session_id: str, draft: SessionDraft) -> CommitResult:
    """Never raises. `db` should be a fresh session; an already-open transaction on it is rolled back first."""
    agent_id = agent.id
    owner_id = agent.user_id
    telegram_chat_id = getattr(agent, "telegram_owner_chat_id", None)
    webhook_url = getattr(agent, "webhook_url", None)  # read BEFORE any rollback expires the instance

    if not owner_id:
        return CommitResult(status=ERROR, message="Agent has no owner account; orders cannot be persisted.")
    if not draft.items and not draft.slot_id:
        return CommitResult(status=INVALID, message="Empty draft.")
    if not draft.customer_name.strip():
        return CommitResult(status=INVALID, message="Customer name missing.")

    key = compute_idempotency_key(agent_id, session_id, draft)
    dialect = db.get_bind().dialect.name
    if db.in_transaction():
        await db.rollback()

    kwargs = dict(agent_id=agent_id, owner_id=owner_id, telegram_chat_id=telegram_chat_id, webhook_url=webhook_url,
                  session_id=session_id, draft=draft, key=key)
    for _attempt in range(MAX_COMMIT_ATTEMPTS):
        try:
            if dialect == "sqlite":
                async with _sqlite_lock():
                    return await _run_txn(db, **kwargs)
            return await _run_txn(db, **kwargs)
        except IntegrityError:
            # Concurrent identical submit (unique idempotency_key) or public_code collision.
            if db.in_transaction():
                await db.rollback()
            existing = await _fetch_order(db, agent_id, key)
            await db.rollback()
            if existing is not None:
                return _result_from_order(existing, replay=True)
            continue
        except Exception:  # noqa: BLE001
            logger.exception("commit_order_acid failed; transaction rolled back")
            if db.in_transaction():
                await db.rollback()
            return CommitResult(status=ERROR, message="Commit failed; nothing was saved.")
    return CommitResult(status=ERROR, message="Could not allocate an order code; nothing was saved.")
