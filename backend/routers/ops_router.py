"""
Phase 3C: Owner operations router + public customer receipt API.

Every owner endpoint resolves the agent scoped to the caller (Agent.user_id == current_user.id)
and answers 404 for missing OR foreign agents, so tenants can't probe each other.
Pure deterministic async Python -- 0 LLM calls.

Wire in main.py:  app.include_router(ops_router)
"""
from __future__ import annotations

import asyncio
import logging
import secrets
from datetime import datetime, timezone
from typing import Any, AsyncIterator, Dict, Literal, Optional

import jwt
from fastapi import APIRouter, Depends, Header, HTTPException, Query
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from backend.config import settings
from backend.database import get_db
from backend.models import Agent, CatalogItem, NotificationOutbox, OrderBooking, ServiceSlot, User
from backend.services import catalog_cache, ops_sse, telegram_bot
from backend.services.auth_service import decode_access_token, get_current_user

logger = logging.getLogger("voxera.ops_router")
router = APIRouter(tags=["ops"])
ops_router = router  # `from backend.routers.ops_router import ops_router`

KEEPALIVE_SECONDS = 15.0  # an idle stream emits ": keepalive" this often; tests shrink it
COUNT_STATUSES = ("pending_owner", "accepted", "ready", "rejected", "completed")
STATUS_TRANSITIONS: Dict[str, frozenset] = {
    "pending_owner": frozenset({"accepted", "rejected", "cancelled"}),
    "accepted": frozenset({"ready", "completed", "cancelled"}),
    "ready": frozenset({"completed"}),
}


class StatusBody(BaseModel):
    status: Literal["accepted", "ready", "rejected", "completed", "cancelled"]
    note: Optional[str] = Field(default=None, max_length=500)


class StockBody(BaseModel):
    in_stock: bool


class IntegrationsBody(BaseModel):
    webhook_url: Optional[str] = None
    rotate_webhook_secret: bool = False


# ---------------------------------------------------------------- helpers
def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(dt: Optional[datetime]) -> Optional[str]:
    return dt.isoformat() if dt else None


def _mask(secret: Optional[str]) -> Optional[str]:
    return f"whsec_****{secret[-4:]}" if secret else None


async def _owned_agent(db: AsyncSession, agent_id: str, user: User) -> Agent:
    agent = (await db.execute(
        select(Agent).where(Agent.id == agent_id, Agent.user_id == user.id)
    )).scalar_one_or_none()
    if agent is None:
        raise HTTPException(status_code=404, detail="Agent not found")
    return agent


async def _owned_order(db: AsyncSession, agent_id: str, order_id: str, user: User) -> OrderBooking:
    order = (await db.execute(select(OrderBooking).where(
        OrderBooking.id == order_id, OrderBooking.agent_id == agent_id, OrderBooking.owner_id == user.id,
    ))).scalar_one_or_none()
    if order is None:
        raise HTTPException(status_code=404, detail="Order not found")
    return order


def _order_row(o: OrderBooking) -> Dict[str, Any]:
    return {
        "id": o.id, "public_code": o.public_code, "order_type": o.order_type, "status": o.status,
        "items_json": o.items_json or [], "verified_total": float(o.verified_total),
        "customer_name": o.customer_name, "customer_phone": o.customer_phone, "slot_id": o.slot_id,
        "resolution_confidence": float(o.resolution_confidence or 0),
        "customer_telegram_linked": bool(o.customer_telegram_chat_id),
        "customer_tracking_url": telegram_bot.build_customer_tracking_link(o.public_code),
        "created_at": _iso(o.created_at), "updated_at": _iso(o.updated_at),
    }


def _unauthorized() -> HTTPException:
    return HTTPException(status_code=401, detail="Not authenticated", headers={"WWW-Authenticate": "Bearer"})


def _subject_from_token(raw: str) -> str:
    """Decodes the session JWT for the ?token= EventSource path using real auth helper."""
    claims = decode_access_token(raw)
    subject = claims.get("sub")
    if not subject:
        raise _unauthorized()
    return str(subject)


async def _user_for_stream(db: AsyncSession, authorization: Optional[str], token: Optional[str]) -> User:
    """EventSource cannot send headers, so accept a Bearer header OR ?token=<jwt>."""
    raw = None
    if authorization and authorization.lower().startswith("bearer "):
        raw = authorization[7:].strip()
    elif token:
        raw = token.strip()
    if not raw:
        raise _unauthorized()
    user = (await db.execute(select(User).where(User.id == _subject_from_token(raw)))).scalar_one_or_none()
    if user is None:
        raise _unauthorized()
    return user


# ---------------------------------------------------------------- owner endpoints
@router.get("/api/agents/{agent_id}/ops/overview")
async def overview(agent_id: str, db: AsyncSession = Depends(get_db),
                   user: User = Depends(get_current_user)) -> Dict[str, Any]:
    agent = await _owned_agent(db, agent_id, user)
    order_scope = (OrderBooking.agent_id == agent_id, OrderBooking.owner_id == user.id)
    by_status = dict((await db.execute(
        select(OrderBooking.status, func.count()).where(*order_scope).group_by(OrderBooking.status)
    )).all())
    counts = {s: int(by_status.get(s, 0)) for s in COUNT_STATUSES}
    counts["total"] = int(sum(by_status.values()))
    orders = (await db.execute(
        select(OrderBooking).where(*order_scope)
        .order_by(OrderBooking.created_at.desc(), OrderBooking.id.desc()).limit(50)
    )).scalars().all()
    items = (await db.execute(select(CatalogItem).where(
        CatalogItem.agent_id == agent_id, CatalogItem.owner_id == user.id,
    ).order_by(CatalogItem.name))).scalars().all()
    slots = (await db.execute(select(ServiceSlot).where(
        ServiceSlot.agent_id == agent_id, ServiceSlot.owner_id == user.id,
    ).order_by(ServiceSlot.slot_label))).scalars().all()
    return {
        "agent": {
            "id": agent.id, "name": agent.name, "business_type": agent.business_type,
            "active_version": agent.active_version,
            "telegram_linked": bool(agent.telegram_owner_chat_id),
            "webhook_url": agent.webhook_url, "webhook_configured": bool(agent.webhook_url),
            "webhook_secret_masked": _mask(agent.webhook_secret),
        },
        "counts": counts,
        "orders": [_order_row(o) for o in orders],
        "catalog_items": [{"id": i.id, "name": i.name, "category": i.category, "price": float(i.price),
                           "in_stock": bool(i.in_stock), "variants": list(i.variants or [])} for i in items],
        "service_slots": [{"id": s.id, "slot_label": s.slot_label, "capacity": s.capacity,
                           "booked_count": s.booked_count, "is_active": bool(s.is_active)} for s in slots],
    }


@router.patch("/api/agents/{agent_id}/ops/orders/{order_id}/status")
async def update_order_status(agent_id: str, order_id: str, body: StatusBody,
                              db: AsyncSession = Depends(get_db),
                              user: User = Depends(get_current_user)) -> Dict[str, Any]:
    agent = await _owned_agent(db, agent_id, user)
    order = await _owned_order(db, agent_id, order_id, user)
    previous = order.status
    if body.status not in STATUS_TRANSITIONS.get(previous, frozenset()):
        raise HTTPException(status_code=409, detail=f"Cannot move order from '{previous}' to '{body.status}'")

    now = _now()
    # Conditional UPDATE: a double-tap or a Telegram click racing this request loses cleanly.
    result = await db.execute(
        update(OrderBooking)
        .where(OrderBooking.id == order.id, OrderBooking.status == previous)
        .values(status=body.status, updated_at=now)
    )
    if result.rowcount != 1:
        await db.rollback()
        raise HTTPException(status_code=409, detail="Order changed concurrently; refresh and retry")
    order.status = body.status
    order.updated_at = now

    event_payload = {
        "event": "order.status_updated", "agent_id": agent_id, "order_id": order.id,
        "public_code": order.public_code, "status": body.status, "previous_status": previous,
        "note": body.note, "updated_at": now.isoformat(),
    }
    enqueued = 0
    if order.customer_telegram_chat_id:
        db.add(NotificationOutbox(agent_id=agent_id, owner_id=user.id, order_id=order.id,
                                  channel="telegram_customer", payload_json=dict(event_payload)))
        enqueued += 1
    if agent.webhook_url:
        db.add(NotificationOutbox(agent_id=agent_id, owner_id=user.id, order_id=order.id,
                                  channel="webhook", payload_json=dict(event_payload)))
        enqueued += 1
    await db.commit()

    ops_sse.publish(agent_id, "order.status_updated", event_payload)
    return {"order_id": order.id, "public_code": order.public_code, "status": body.status,
            "previous_status": previous, "outbox_enqueued": enqueued}


@router.patch("/api/agents/{agent_id}/ops/catalog/{item_id}/stock")
async def update_stock(agent_id: str, item_id: str, body: StockBody,
                       db: AsyncSession = Depends(get_db),
                       user: User = Depends(get_current_user)) -> Dict[str, Any]:
    await _owned_agent(db, agent_id, user)
    item = (await db.execute(select(CatalogItem).where(
        CatalogItem.id == item_id, CatalogItem.agent_id == agent_id, CatalogItem.owner_id == user.id,
    ))).scalar_one_or_none()
    if item is None:
        raise HTTPException(status_code=404, detail="Catalog item not found")
    item.in_stock = body.in_stock
    item.updated_at = _now()
    await db.commit()

    # Write-through: patch the warm RAM snapshot in place. Never invalidate_agent() here --
    # that would evict the cache and force a Neon reload on the next live voice turn.
    catalog_cache.patch_item_stock(agent_id, item_id, body.in_stock)
    payload = {"item_id": item.id, "name": item.name, "in_stock": body.in_stock}
    ops_sse.publish(agent_id, "catalog.stock_updated", payload)
    return payload


@router.put("/api/agents/{agent_id}/ops/integrations")
async def update_integrations(agent_id: str, body: IntegrationsBody,
                              db: AsyncSession = Depends(get_db),
                              user: User = Depends(get_current_user)) -> Dict[str, Any]:
    agent = await _owned_agent(db, agent_id, user)
    new_url = agent.webhook_url
    if "webhook_url" in body.model_fields_set:  # omitted = leave unchanged; null or "" = clear
        raw = (body.webhook_url or "").strip()
        if raw == "":
            new_url = None
        elif raw.lower().startswith(("http://", "https://")):
            new_url = raw
        else:
            raise HTTPException(status_code=422, detail="webhook_url must start with http:// or https://")
    agent.webhook_url = new_url

    secret_once = None
    if body.rotate_webhook_secret or (new_url and not agent.webhook_secret):
        secret_once = f"whsec_{secrets.token_hex(24)}"
        agent.webhook_secret = secret_once
    await db.commit()
    return {
        "agent_id": agent.id, "webhook_url": agent.webhook_url,
        "webhook_configured": bool(agent.webhook_url),
        "webhook_secret_masked": _mask(agent.webhook_secret),
        "webhook_secret_once": secret_once,  # full secret is shown exactly once
    }


async def _event_frames(agent_id: str, active_version: int) -> AsyncIterator[str]:
    async with ops_sse.subscribe(agent_id) as queue:
        yield ops_sse.format_sse("connected", {"agent_id": agent_id, "active_version": active_version})
        while True:
            try:
                frame = await asyncio.wait_for(queue.get(), timeout=KEEPALIVE_SECONDS)
            except asyncio.TimeoutError:
                yield ": keepalive\n\n"
                continue
            yield frame


@router.get("/api/agents/{agent_id}/ops/stream")
async def ops_stream(agent_id: str, token: Optional[str] = Query(default=None),
                     authorization: Optional[str] = Header(default=None),
                     db: AsyncSession = Depends(get_db)) -> StreamingResponse:
    user = await _user_for_stream(db, authorization, token)
    agent = await _owned_agent(db, agent_id, user)
    if ops_sse.subscriber_count(agent_id) >= ops_sse.MAX_SUBSCRIBERS_PER_AGENT:
        raise HTTPException(status_code=503, detail="Too many live dashboards open for this agent")
    return StreamingResponse(
        _event_frames(agent_id, agent.active_version),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "Connection": "keep-alive", "X-Accel-Buffering": "no"},
    )


# ---------------------------------------------------------------- public customer receipt
@router.get("/api/public/orders/{public_code}")
async def public_order(public_code: str, db: AsyncSession = Depends(get_db)) -> Dict[str, Any]:
    order = (await db.execute(
        select(OrderBooking).where(OrderBooking.public_code == public_code)
    )).scalar_one_or_none()
    if order is None:
        raise HTTPException(status_code=404, detail="Order not found")
    return {
        "public_code": order.public_code, "status": order.status, "order_type": order.order_type,
        "items_json": order.items_json or [], "verified_total": float(order.verified_total),
        "customer_name": order.customer_name,
        "telegram_tracking_linked": bool(order.customer_telegram_chat_id),
        "telegram_tracking_url": telegram_bot.build_customer_tracking_link(order.public_code),
        "created_at": _iso(order.created_at), "updated_at": _iso(order.updated_at),
    }
