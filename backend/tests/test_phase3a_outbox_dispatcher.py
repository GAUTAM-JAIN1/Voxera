"""
Phase 3A unit tests: outbox dispatcher, HMAC webhook signing, SLA escalation, replay.

0 LLM calls, 0 live network calls (httpx.MockTransport only), in-memory aiosqlite.
Sync wrapper functions driving asyncio.run(...), matching the Phase 2A/2B test style.
"""
from __future__ import annotations

import asyncio
import uuid
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from backend.database import Base
from backend.models import Agent, CatalogItem, NotificationOutbox, OrderBooking, User
from backend.services import outbox_dispatcher as od

# ----------------------------------------------------------------------------
# Fixtures (plain async helpers; no pytest-asyncio plugin required)
# ----------------------------------------------------------------------------

_ENGINES_TO_DISPOSE: list = []

async def _make_session() -> AsyncSession:
    engine = create_async_engine("sqlite+aiosqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
    _ENGINES_TO_DISPOSE.append(engine)
    return factory()

@pytest.fixture(autouse=True)
def _dispose_engines_after_test():
    yield
    while _ENGINES_TO_DISPOSE:
        engine = _ENGINES_TO_DISPOSE.pop()
        asyncio.run(engine.dispose())

async def _seed_agent(db: AsyncSession, **overrides) -> Agent:
    owner = User(id=str(uuid.uuid4()), name="Owner", email=f"{uuid.uuid4()}@voxera.test", password_hash="x")
    db.add(owner)
    defaults = dict(id=str(uuid.uuid4()), user_id=owner.id, name="Test Agent",
                    webhook_url="https://example.test/hook", webhook_secret="s3cr3t",
                    telegram_owner_chat_id=None)
    defaults.update(overrides)
    agent = Agent(**defaults)
    db.add(agent)
    await db.flush()
    return agent

async def _seed_order(db: AsyncSession, agent: Agent, *, age_seconds: int, status: str = "pending_owner") -> OrderBooking:
    created = datetime.now(timezone.utc) - timedelta(seconds=age_seconds)
    order = OrderBooking(
        id=str(uuid.uuid4()), public_code=f"VX-{uuid.uuid4().hex[:4]}", agent_id=agent.id, owner_id=agent.user_id,
        session_id="sess-1", idempotency_key=str(uuid.uuid4()), order_type="order", items_json=[],
        verified_total="10.00", customer_name="Alice", status=status, created_at=created,
    )
    db.add(order)
    await db.flush()
    return order

def _outbox_row(agent: Agent, order: OrderBooking, channel: str, **overrides) -> NotificationOutbox:
    defaults = dict(id=str(uuid.uuid4()), agent_id=agent.id, owner_id=agent.user_id, order_id=order.id,
                    channel=channel, payload_json={"event": "order.created", "public_code": order.public_code},
                    status="pending", attempts=0)
    defaults.update(overrides)
    return NotificationOutbox(**defaults)

def _client_for(handler) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))

def run(coro):
    return asyncio.run(coro)

# ----------------------------------------------------------------------------
# 1-4: HMAC signing & verification
# ----------------------------------------------------------------------------

def test_sign_and_verify_valid():
    sig = od.sign_webhook_payload("secret", "1000", b'{"a":1}')
    assert sig.startswith("sha256=")
    assert od.verify_webhook_signature("secret", "1000", b'{"a":1}', sig)

def test_verify_rejects_tampered_payload():
    sig = od.sign_webhook_payload("secret", "1000", b'{"a":1}')
    assert not od.verify_webhook_signature("secret", "1000", b'{"a":2}', sig)

def test_verify_rejects_wrong_secret():
    sig = od.sign_webhook_payload("secret", "1000", b'{"a":1}')
    assert not od.verify_webhook_signature("other", "1000", b'{"a":1}', sig)

def test_verify_rejects_wrong_timestamp():
    sig = od.sign_webhook_payload("secret", "1000", b'{"a":1}')
    assert not od.verify_webhook_signature("secret", "2000", b'{"a":1}', sig)

# ----------------------------------------------------------------------------
# 5-8: webhook delivery, retry/backoff, terminal failure
# ----------------------------------------------------------------------------

def test_webhook_200_delivery_marks_sent_with_signature_and_timestamp():
    async def body():
        db = await _make_session()
        agent = await _seed_agent(db)
        order = await _seed_order(db, agent, age_seconds=1)
        row = _outbox_row(agent, order, "webhook")
        db.add(row)
        await db.flush()

        captured = {}

        def handler(request: httpx.Request) -> httpx.Response:
            captured["headers"] = request.headers
            return httpx.Response(200)

        stats = await od.dispatch_pending_batch(db, http_client=_client_for(handler))
        assert stats.sent == 1
        await db.refresh(row)
        assert row.status == "sent"
        assert row.http_status == 200
        assert row.attempts == 1
        ts = captured["headers"]["X-Voxera-Timestamp"]
        sig = captured["headers"]["X-Voxera-Signature"]
        assert od.verify_webhook_signature("s3cr3t", ts, od._canonical_json(row.payload_json), sig)

    run(body())

def test_webhook_500_then_timeout_schedule_exponential_backoff():
    async def body():
        db = await _make_session()
        agent = await _seed_agent(db)
        order = await _seed_order(db, agent, age_seconds=1)
        row = _outbox_row(agent, order, "webhook")
        db.add(row)
        await db.flush()

        def handler_500(request: httpx.Request) -> httpx.Response:
            return httpx.Response(500)

        await od.dispatch_pending_batch(db, http_client=_client_for(handler_500))
        await db.refresh(row)
        assert row.status == "pending"
        assert row.attempts == 1
        gap1 = (od._aware(row.next_retry_at) - datetime.now(timezone.utc)).total_seconds()
        assert 5 < gap1 <= 10

        row.next_retry_at = None  # force it due again

        def handler_timeout(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectTimeout("boom", request=request)

        await od.dispatch_pending_batch(db, http_client=_client_for(handler_timeout))
        await db.refresh(row)
        assert row.status == "pending"
        assert row.attempts == 2
        gap2 = (od._aware(row.next_retry_at) - datetime.now(timezone.utc)).total_seconds()
        assert 25 < gap2 <= 30

    run(body())

def test_webhook_third_attempt_marks_failed():
    async def body():
        db = await _make_session()
        agent = await _seed_agent(db)
        order = await _seed_order(db, agent, age_seconds=1)
        row = _outbox_row(agent, order, "webhook", attempts=2)
        db.add(row)
        await db.flush()

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(503)

        await od.dispatch_pending_batch(db, http_client=_client_for(handler))
        await db.refresh(row)
        assert row.attempts == 3
        assert row.status == "failed"

    run(body())

def test_batch_isolation_failing_webhook_does_not_block_other_rows():
    async def body():
        db = await _make_session()
        agent = await _seed_agent(db)
        order = await _seed_order(db, agent, age_seconds=1)
        bad = _outbox_row(agent, order, "webhook")
        good = _outbox_row(agent, order, "owner_dashboard")
        db.add_all([bad, good])
        await db.flush()

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(500)

        stats = await od.dispatch_pending_batch(db, http_client=_client_for(handler))
        await db.refresh(bad)
        await db.refresh(good)
        assert stats.processed == 2
        assert bad.status == "pending"
        assert good.status == "sent"

    run(body())

# ----------------------------------------------------------------------------
# 9-10: pluggable channel registry
# ----------------------------------------------------------------------------

def test_register_channel_handler_routes_telegram_owner():
    async def body():
        db = await _make_session()
        agent = await _seed_agent(db)
        order = await _seed_order(db, agent, age_seconds=1)
        row = _outbox_row(agent, order, "telegram_owner")
        db.add(row)
        await db.flush()

        seen = {}

        async def fake_handler(ctx: od.DeliveryContext) -> od.DeliveryOutcome:
            seen["channel"] = ctx.row.channel
            seen["payload"] = ctx.row.payload_json
            return od.DeliveryOutcome(success=True, http_status=200)

        od.register_channel_handler("telegram_owner", fake_handler)
        try:
            await od.dispatch_pending_batch(db)
        finally:
            od._CHANNEL_HANDLERS.pop("telegram_owner", None)

        await db.refresh(row)
        assert row.status == "sent"
        assert seen["channel"] == "telegram_owner"
        assert seen["payload"]["event"] == "order.created"

    run(body())

def test_register_channel_handler_overrides_owner_dashboard():
    async def body():
        db = await _make_session()
        agent = await _seed_agent(db)
        order = await _seed_order(db, agent, age_seconds=1)
        row = _outbox_row(agent, order, "owner_dashboard")
        db.add(row)
        await db.flush()

        seen = {}

        async def fake_handler(ctx: od.DeliveryContext) -> od.DeliveryOutcome:
            seen["channel"] = ctx.row.channel
            return od.DeliveryOutcome(success=True, http_status=None)

        od.register_channel_handler("owner_dashboard", fake_handler)
        try:
            stats = await od.dispatch_pending_batch(db)
        finally:
            od._CHANNEL_HANDLERS.pop("owner_dashboard", None)

        assert stats.sent == 1
        assert seen["channel"] == "owner_dashboard"

    run(body())

def test_register_owner_dashboard_listener_is_invoked():
    async def body():
        db = await _make_session()
        agent = await _seed_agent(db)
        order = await _seed_order(db, agent, age_seconds=1)
        row = _outbox_row(agent, order, "owner_dashboard")
        db.add(row)
        await db.flush()

        received = []
        od.register_owner_dashboard_listener(received.append)
        try:
            stats = await od.dispatch_pending_batch(db)
        finally:
            od._OWNER_DASHBOARD_LISTENERS.clear()

        assert stats.sent == 1
        assert len(received) == 1
        assert received[0]["event"] == "order.created"

    run(body())

# ----------------------------------------------------------------------------
# 11-16: 90s owner SLA escalation
# ----------------------------------------------------------------------------

def test_sla_escalation_order_younger_than_90s_not_escalated():
    async def body():
        db = await _make_session()
        agent = await _seed_agent(db)
        await _seed_order(db, agent, age_seconds=10)
        count = await od.check_owner_sla_escalations(db, sla_seconds=90)
        assert count == 0

    run(body())

def test_sla_escalation_older_order_escalates_once():
    async def body():
        db = await _make_session()
        agent = await _seed_agent(db, telegram_owner_chat_id="chat-123")
        order = await _seed_order(db, agent, age_seconds=120)
        count = await od.check_owner_sla_escalations(db, sla_seconds=90)
        assert count == 1

        rows = (await db.execute(
            NotificationOutbox.__table__.select().where(NotificationOutbox.order_id == order.id)
        )).all()
        channels = {r.channel for r in rows}
        assert "owner_dashboard" in channels
        assert "telegram_owner" in channels

    run(body())

def test_sla_escalation_second_sweep_does_not_duplicate():
    async def body():
        db = await _make_session()
        agent = await _seed_agent(db)
        await _seed_order(db, agent, age_seconds=120)
        first = await od.check_owner_sla_escalations(db, sla_seconds=90)
        second = await od.check_owner_sla_escalations(db, sla_seconds=90)
        assert first == 1
        assert second == 0

    run(body())

def test_sla_escalation_accepted_orders_never_escalated():
    async def body():
        db = await _make_session()
        agent = await _seed_agent(db)
        await _seed_order(db, agent, age_seconds=200, status="accepted")
        count = await od.check_owner_sla_escalations(db, sla_seconds=90)
        assert count == 0

    run(body())

def test_sla_escalation_rejected_orders_never_escalated():
    async def body():
        db = await _make_session()
        agent = await _seed_agent(db)
        await _seed_order(db, agent, age_seconds=200, status="rejected")
        count = await od.check_owner_sla_escalations(db, sla_seconds=90)
        assert count == 0

    run(body())

# ----------------------------------------------------------------------------
# 17-18: tenant-scoped replay helper
# ----------------------------------------------------------------------------

def test_replay_outbox_delivery_succeeds_with_signature_and_latency():
    async def body():
        db = await _make_session()
        agent = await _seed_agent(db)
        order = await _seed_order(db, agent, age_seconds=1)
        row = _outbox_row(agent, order, "webhook", status="failed", attempts=3)
        db.add(row)
        await db.flush()

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200)

        result = await od.replay_outbox_delivery(db, row.id, agent.user_id, http_client=_client_for(handler))
        assert result.status == "sent"
        assert result.http_status == 200
        assert result.latency_ms >= 0
        assert result.signature is not None and result.signature.startswith("sha256=")

    run(body())

def test_replay_outbox_delivery_raises_lookup_error_for_wrong_owner():
    async def body():
        db = await _make_session()
        agent = await _seed_agent(db)
        order = await _seed_order(db, agent, age_seconds=1)
        row = _outbox_row(agent, order, "webhook")
        db.add(row)
        await db.flush()

        with pytest.raises(LookupError):
            await od.replay_outbox_delivery(db, row.id, "someone-else-owner-id")

    run(body())
