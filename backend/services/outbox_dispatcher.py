"""
Phase 3A: Transactional Outbox Dispatcher + HMAC-SHA256 Signed Webhook Delivery
+ 90s Owner SLA Escalation.

Pure deterministic async Python -- 0 LLM calls anywhere in this module.
Compatible with both Neon PostgreSQL (SELECT ... FOR UPDATE SKIP LOCKED) and
in-memory aiosqlite used by the unit tests (plain SELECT; sqlite has no
SKIP LOCKED support and only ever runs single-writer in these tests anyway).

Does not modify main.py, models.py, order_commit.py, voice_io.py, or frontend/.
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import os
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Awaitable, Callable, Dict, List, Optional

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.models import Agent, NotificationOutbox, OrderBooking, User

logger = logging.getLogger("voxera.outbox_dispatcher")

BACKOFF_SECONDS = [10, 30, 90]
MAX_ATTEMPTS_BEFORE_FAILED = 3

# ----------------------------------------------------------------------------
# 1. HMAC-SHA256 webhook signing helpers (exported for tests & /developers)
# ----------------------------------------------------------------------------

def sign_webhook_payload(secret: str, timestamp: str, body: bytes) -> str:
    """Returns "sha256=<hex>" computed over f"{timestamp}." + body."""
    mac = hmac.new(secret.encode("utf-8"), f"{timestamp}.".encode("utf-8") + body, hashlib.sha256)
    return f"sha256={mac.hexdigest()}"

def verify_webhook_signature(secret: str, timestamp: str, body: bytes, signature: str) -> bool:
    expected = sign_webhook_payload(secret, timestamp, body)
    return hmac.compare_digest(expected, signature)

def _canonical_json(payload: Dict[str, Any]) -> bytes:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")

# ----------------------------------------------------------------------------
# 2. Pluggable channel registry (zero circular imports for Task 3B / 3C)
# ----------------------------------------------------------------------------

@dataclass
class DeliveryOutcome:
    success: bool
    http_status: Optional[int] = None
    error: Optional[str] = None

@dataclass
class DeliveryContext:
    db: AsyncSession
    row: NotificationOutbox
    agent: Optional[Agent]
    http_client: httpx.AsyncClient

ChannelHandler = Callable[[DeliveryContext], Awaitable[DeliveryOutcome]]

_CHANNEL_HANDLERS: Dict[str, ChannelHandler] = {}
# Lightweight subscribe-only hook for Task 3C's SSE bus -- does NOT replace the
# default owner_dashboard handler (use register_channel_handler for a full
# override, e.g. Task 3B's telegram_owner/telegram_customer handlers).
_OWNER_DASHBOARD_LISTENERS: List[Callable[[Dict[str, Any]], Any]] = []

def register_channel_handler(channel: str, handler: ChannelHandler) -> None:
    """Replaces (or adds) the delivery handler for `channel`. Last writer wins."""
    _CHANNEL_HANDLERS[channel] = handler

def register_owner_dashboard_listener(listener: Callable[[Dict[str, Any]], Any]) -> None:
    """Lets ops_router.py's SSE bus observe owner_dashboard events (sync or async callables)."""
    _OWNER_DASHBOARD_LISTENERS.append(listener)

async def _handle_webhook(ctx: DeliveryContext) -> DeliveryOutcome:
    agent = ctx.agent
    url = getattr(agent, "webhook_url", None) if agent else None
    if not url:
        return DeliveryOutcome(success=False, error="agent has no webhook_url configured")
    secret = getattr(agent, "webhook_secret", None) if agent else None
    body = _canonical_json(ctx.row.payload_json or {})
    timestamp = str(int(time.time()))
    headers = {
        "Content-Type": "application/json",
        "X-Voxera-Event": str((ctx.row.payload_json or {}).get("event", "")),
        "X-Voxera-Delivery-Id": ctx.row.id,
        "X-Voxera-Timestamp": timestamp,
    }
    if secret:
        headers["X-Voxera-Signature"] = sign_webhook_payload(secret, timestamp, body)
    try:
        resp = await ctx.http_client.post(url, content=body, headers=headers)
    except Exception as exc:  # noqa: BLE001 -- any network/timeout error is a retryable failure
        return DeliveryOutcome(success=False, error=f"request failed: {exc}"[:500])
    ok = 200 <= resp.status_code < 300
    return DeliveryOutcome(success=ok, http_status=resp.status_code,
                            error=None if ok else f"non-2xx response: {resp.status_code}")

async def _handle_owner_dashboard(ctx: DeliveryContext) -> DeliveryOutcome:
    payload = dict(ctx.row.payload_json or {})
    row_agent_id = getattr(ctx.row, "agent_id", None)
    if row_agent_id:
        payload.setdefault("agent_id", str(row_agent_id))
    for listener in list(_OWNER_DASHBOARD_LISTENERS):
        try:
            result = listener(payload)
            if asyncio.iscoroutine(result):
                await result
        except Exception:  # noqa: BLE001
            logger.exception("owner_dashboard listener raised")
    return DeliveryOutcome(success=True, http_status=None, error=None)  # 0 network hops

def _format_telegram_text(payload: Dict[str, Any]) -> str:
    event = payload.get("event", "notification")
    code = payload.get("public_code", "")
    if event == "order.sla_escalated":
        return f"Order {code} still pending after {payload.get('wait_seconds', '?')}s -- please respond."
    slot = payload.get("slot_label")
    if slot:
        return f"New appointment {code} -- {payload.get('customer_name', '')}, slot: {slot}"
    return f"New order {code} -- {payload.get('customer_name', '')}, total {payload.get('verified_total', '')}"

async def _handle_telegram(ctx: DeliveryContext) -> DeliveryOutcome:
    payload = ctx.row.payload_json or {}
    if ctx.row.channel == "telegram_owner":
        chat_id = getattr(ctx.agent, "telegram_owner_chat_id", None) if ctx.agent else None
    else:
        chat_id = payload.get("chat_id") or payload.get("customer_telegram_chat_id")
    token = os.environ.get("TELEGRAM_BOT_TOKEN")
    if not chat_id:
        return DeliveryOutcome(success=False, error="no telegram chat_id available")
    if not token:
        return DeliveryOutcome(success=False, error="TELEGRAM_BOT_TOKEN not configured")
    try:
        resp = await ctx.http_client.post(
            f"https://api.telegram.org/bot{token}/sendMessage",
            json={"chat_id": chat_id, "text": _format_telegram_text(payload)},
        )
    except Exception as exc:  # noqa: BLE001
        return DeliveryOutcome(success=False, error=f"telegram request failed: {exc}"[:500])
    ok = 200 <= resp.status_code < 300
    return DeliveryOutcome(success=ok, http_status=resp.status_code,
                            error=None if ok else f"telegram non-2xx: {resp.status_code}")

async def _handle_email(ctx: DeliveryContext) -> DeliveryOutcome:
    api_key = os.environ.get("RESEND_API_KEY")
    payload = ctx.row.payload_json or {}
    to_addr = payload.get("email")
    if not api_key:
        return DeliveryOutcome(success=False, error="RESEND_API_KEY not configured; email skipped")
    if not to_addr:
        return DeliveryOutcome(success=False, error="no recipient email in payload")
    try:
        resp = await ctx.http_client.post(
            "https://api.resend.com/emails",
            headers={"Authorization": f"Bearer {api_key}"},
            json={"from": "orders@voxera.app", "to": [to_addr],
                  "subject": f"Voxera: {payload.get('event', 'notification')}",
                  "text": json.dumps(payload)},
        )
    except Exception as exc:  # noqa: BLE001
        return DeliveryOutcome(success=False, error=f"resend request failed: {exc}"[:500])
    ok = 200 <= resp.status_code < 300
    return DeliveryOutcome(success=ok, http_status=resp.status_code,
                            error=None if ok else f"resend non-2xx: {resp.status_code}")

_DEFAULT_HANDLERS: Dict[str, ChannelHandler] = {
    "webhook": _handle_webhook,
    "owner_dashboard": _handle_owner_dashboard,
    "telegram_owner": _handle_telegram,
    "telegram_customer": _handle_telegram,
    "email": _handle_email,
}

def _resolve_handler(channel: str) -> Optional[ChannelHandler]:
    return _CHANNEL_HANDLERS.get(channel) or _DEFAULT_HANDLERS.get(channel)

# ----------------------------------------------------------------------------
# 3. Batch dispatch & exponential retry
# ----------------------------------------------------------------------------

@dataclass
class DispatchStats:
    processed: int = 0
    sent: int = 0
    retried: int = 0
    failed: int = 0

async def _apply_outcome(row: NotificationOutbox, outcome: DeliveryOutcome, stats: DispatchStats) -> None:
    row.attempts += 1
    row.http_status = outcome.http_status
    row.last_error = outcome.error
    if outcome.success:
        row.status = "sent"
        row.next_retry_at = None
        stats.sent += 1
        return
    if row.attempts >= MAX_ATTEMPTS_BEFORE_FAILED:
        row.status = "failed"
        stats.failed += 1
    else:
        delay = BACKOFF_SECONDS[min(row.attempts - 1, len(BACKOFF_SECONDS) - 1)]
        row.status = "pending"
        row.next_retry_at = datetime.now(timezone.utc) + timedelta(seconds=delay)
        stats.retried += 1

async def dispatch_pending_batch(
    db: AsyncSession, limit: int = 20, http_client: Optional[httpx.AsyncClient] = None
) -> DispatchStats:
    stats = DispatchStats()
    now = datetime.now(timezone.utc)
    dialect = db.get_bind().dialect.name

    stmt = (
        select(NotificationOutbox)
        .where(
            NotificationOutbox.status == "pending",
            (NotificationOutbox.next_retry_at.is_(None)) | (NotificationOutbox.next_retry_at <= now),
        )
        .order_by(NotificationOutbox.created_at)
        .limit(limit)
    )
    if dialect == "postgresql":
        stmt = stmt.with_for_update(skip_locked=True)

    rows = (await db.execute(stmt)).scalars().all()
    if not rows:
        return stats

    owned_client = http_client is None
    client = http_client or httpx.AsyncClient(timeout=5.0)
    agent_cache: Dict[str, Optional[Agent]] = {}
    try:
        for row in rows:
            stats.processed += 1
            try:
                if row.agent_id not in agent_cache:
                    agent_cache[row.agent_id] = (
                        await db.execute(select(Agent).where(Agent.id == row.agent_id))
                    ).scalar_one_or_none()
                agent = agent_cache[row.agent_id]
                handler = _resolve_handler(row.channel)
                if handler is None:
                    outcome = DeliveryOutcome(success=False, error=f"no handler registered for channel '{row.channel}'")
                else:
                    outcome = await handler(DeliveryContext(db=db, row=row, agent=agent, http_client=client))
            except Exception as exc:  # noqa: BLE001 -- one bad row must never block the batch
                logger.exception("outbox delivery raised for row %s", row.id)
                outcome = DeliveryOutcome(success=False, error=str(exc)[:500])
            await _apply_outcome(row, outcome, stats)
        await db.commit()
    finally:
        if owned_client:
            await client.aclose()
    return stats

# ----------------------------------------------------------------------------
# 4. 90-second owner SLA escalation
# ----------------------------------------------------------------------------

def _aware(dt: datetime) -> datetime:
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)

async def check_owner_sla_escalations(db: AsyncSession, sla_seconds: int = 90) -> int:
    now = datetime.now(timezone.utc)
    cutoff = now - timedelta(seconds=sla_seconds)

    overdue = (
        await db.execute(
            select(OrderBooking).where(
                OrderBooking.status == "pending_owner",
                OrderBooking.created_at <= cutoff,
            )
        )
    ).scalars().all()

    escalated = 0
    for order in overdue:
        existing = (
            await db.execute(select(NotificationOutbox).where(NotificationOutbox.order_id == order.id))
        ).scalars().all()
        if any((r.payload_json or {}).get("event") == "order.sla_escalated" for r in existing):
            continue  # already escalated once -- never spam

        agent = (await db.execute(select(Agent).where(Agent.id == order.agent_id))).scalar_one_or_none()
        wait_seconds = int((now - _aware(order.created_at)).total_seconds())
        payload = {
            "event": "order.sla_escalated",
            "order_id": order.id,
            "public_code": order.public_code,
            "wait_seconds": wait_seconds,
        }
        db.add(NotificationOutbox(agent_id=order.agent_id, owner_id=order.owner_id, order_id=order.id,
                                  channel="owner_dashboard", payload_json=dict(payload),
                                  status="pending", attempts=0))
        if agent and getattr(agent, "telegram_owner_chat_id", None):
            db.add(NotificationOutbox(agent_id=order.agent_id, owner_id=order.owner_id, order_id=order.id,
                                      channel="telegram_owner", payload_json=dict(payload),
                                      status="pending", attempts=0))
        if os.environ.get("RESEND_API_KEY"):
            owner = (await db.execute(select(User).where(User.id == order.owner_id))).scalar_one_or_none()
            if owner and owner.email:
                db.add(NotificationOutbox(agent_id=order.agent_id, owner_id=order.owner_id, order_id=order.id,
                                          channel="email", payload_json={**payload, "email": owner.email},
                                          status="pending", attempts=0))
        escalated += 1

    if escalated:
        await db.flush()
    await db.commit()
    return escalated

# ----------------------------------------------------------------------------
# 5. Tenant-scoped replay helper (for Task 4A /developers webhook replay)
# ----------------------------------------------------------------------------

@dataclass
class ReplayResult:
    outbox_id: str
    channel: str
    status: str
    http_status: Optional[int]
    latency_ms: float
    signature: Optional[str]
    error: Optional[str]

async def replay_outbox_delivery(
    db: AsyncSession, outbox_id: str, owner_id: str, http_client: Optional[httpx.AsyncClient] = None
) -> ReplayResult:
    row = (
        await db.execute(select(NotificationOutbox).where(NotificationOutbox.id == outbox_id))
    ).scalar_one_or_none()
    if row is None or row.owner_id != owner_id:
        raise LookupError(f"outbox row '{outbox_id}' not found for owner '{owner_id}'")

    agent = (await db.execute(select(Agent).where(Agent.id == row.agent_id))).scalar_one_or_none()
    signature: Optional[str] = None
    if row.channel == "webhook" and agent and getattr(agent, "webhook_secret", None):
        signature = sign_webhook_payload(agent.webhook_secret, str(int(time.time())), _canonical_json(row.payload_json or {}))

    owned_client = http_client is None
    client = http_client or httpx.AsyncClient(timeout=5.0)
    start = time.monotonic()
    try:
        handler = _resolve_handler(row.channel)
        if handler is None:
            outcome = DeliveryOutcome(success=False, error=f"no handler registered for channel '{row.channel}'")
        else:
            outcome = await handler(DeliveryContext(db=db, row=row, agent=agent, http_client=client))
    finally:
        if owned_client:
            await client.aclose()
    latency_ms = (time.monotonic() - start) * 1000.0

    stats = DispatchStats()
    await _apply_outcome(row, outcome, stats)
    await db.commit()

    return ReplayResult(outbox_id=row.id, channel=row.channel, status=row.status, http_status=row.http_status,
                         latency_ms=latency_ms, signature=signature, error=outcome.error)

# ----------------------------------------------------------------------------
# 6. Lightweight lifespan worker hooks (512MB RAM safe -- single guarded task)
# ----------------------------------------------------------------------------

_worker_task: Optional[asyncio.Task] = None
_worker_stop_event: Optional[asyncio.Event] = None

async def _worker_loop(interval_seconds: float, stop_event: asyncio.Event) -> None:
    from backend.database import async_session_factory  # local import avoids import-time coupling

    while not stop_event.is_set():
        try:
            async with async_session_factory() as db:
                await dispatch_pending_batch(db)
                await check_owner_sla_escalations(db)
        except Exception:  # noqa: BLE001 -- never crash FastAPI
            logger.exception("outbox worker tick failed")
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=interval_seconds)
        except asyncio.TimeoutError:
            pass

class _StartWorkerAwaitable:
    def __await__(self):
        async def _noop():
            return None
        return _noop().__await__()

def start_outbox_worker(interval_seconds: float = 5.0) -> Any:
    global _worker_task, _worker_stop_event
    if _worker_task is not None and not _worker_task.done():
        return _StartWorkerAwaitable()
    _worker_stop_event = asyncio.Event()
    _worker_task = asyncio.create_task(_worker_loop(interval_seconds, _worker_stop_event))
    return _StartWorkerAwaitable()

async def stop_outbox_worker() -> None:
    global _worker_task, _worker_stop_event
    if _worker_stop_event is not None:
        _worker_stop_event.set()
    if _worker_task is not None:
        try:
            await asyncio.wait_for(_worker_task, timeout=5.0)
        except asyncio.TimeoutError:
            _worker_task.cancel()
        except Exception:  # noqa: BLE001
            pass
    _worker_task = None
    _worker_stop_event = None
