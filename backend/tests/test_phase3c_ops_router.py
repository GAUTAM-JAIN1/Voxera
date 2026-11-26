"""
Phase 3C tests: 18 fast deterministic checks. 0 LLM calls, 0 live network calls.

File-backed SQLite with NullPool, so every session opens its own connection: safe across the
TestClient portal thread and the asyncio.run loops used for seeding and direct calls.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace

import jwt
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

import backend.routers.ops_router as ops_mod
from backend.config import settings
from backend.database import Base, get_db
from backend.models import Agent, CatalogItem, NotificationOutbox, OrderBooking, ServiceSlot, User
from backend.services.auth_service import create_access_token
from backend.services import catalog_cache, ops_sse
from backend.services import outbox_dispatcher as od

T0 = datetime(2026, 11, 25, 8, 0, tzinfo=timezone.utc)
WRONG_SECRET = "another-secret-value-that-is-long-enough-123"


# ---------------------------------------------------------------- helpers
def _token(user_id: str) -> str:
    return create_access_token(user_id=user_id, email=f"{user_id}@t.test")


def _bearer(user_id: str) -> dict:
    return {"Authorization": f"Bearer {_token(user_id)}"}


def _run(env, fn):
    async def _wrapped():
        async with env.factory() as db:
            return await fn(db)
    return asyncio.run(_wrapped())


def _write(env, fn):
    async def _wrapped():
        async with env.factory() as db:
            result = await fn(db)
            await db.commit()
            return result
    return asyncio.run(_wrapped())


def _spy_publish(monkeypatch) -> list:
    events: list = []
    monkeypatch.setattr(ops_sse, "publish",
                        lambda agent_id, event_type, data: events.append((agent_id, event_type, data)) or 1)
    return events


def _outbox_channels(env, order_id: str) -> list:
    async def _q(db):
        rows = (await db.execute(select(NotificationOutbox).where(NotificationOutbox.order_id == order_id))).scalars().all()
        return [r.channel for r in rows]
    return _run(env, _q)


def _one(env, model, row_id: str):
    async def _q(db):
        return (await db.execute(select(model).where(model.id == row_id))).scalar_one()
    return _run(env, _q)


def _bare_agent(agent_id: str, owner_id: str):
    async def _add(db):
        db.add(Agent(id=agent_id, user_id=owner_id, name="Fresh", business_type="general"))
    return _add


# ---------------------------------------------------------------- fixtures
@pytest.fixture(autouse=True)
def _reset_globals():
    ops_sse._subscribers.clear()
    catalog_cache._clear_cache_for_tests()
    yield
    ops_sse._subscribers.clear()
    catalog_cache._clear_cache_for_tests()


@pytest.fixture
def env(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'ops.db'}", poolclass=NullPool)
    factory = async_sessionmaker(engine, expire_on_commit=False)

    async def _create_tables():
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)

    asyncio.run(_create_tables())

    async def _session_override():
        async with factory() as session:
            yield session

    app = FastAPI()
    app.include_router(ops_mod.ops_router)
    app.dependency_overrides[get_db] = _session_override
    return SimpleNamespace(engine=engine, factory=factory, client=TestClient(app))


@pytest.fixture
def seeded(env):
    ids = SimpleNamespace(
        owner=str(uuid.uuid4()), foreign=str(uuid.uuid4()),
        agent=str(uuid.uuid4()), foreign_agent=str(uuid.uuid4()),
        item=str(uuid.uuid4()), slot=str(uuid.uuid4()),
        order_pending=str(uuid.uuid4()), order_unlinked=str(uuid.uuid4()),
        order_accepted=str(uuid.uuid4()), order_rejected=str(uuid.uuid4()),
        code_pending="VX-1001", code_accepted="VX-1002", code_rejected="VX-1003", code_unlinked="VX-1004",
    )

    def _order(oid, code, status, minutes, chat=None):
        return OrderBooking(
            id=oid, public_code=code, agent_id=ids.agent, owner_id=ids.owner, session_id="sess-1",
            idempotency_key=f"idem-{code}", order_type="order", status=status,
            items_json=[{"item_id": ids.item, "name": "Mutton Biryani", "variant": "Full",
                         "unit_price": "240.00", "qty": 2}],
            verified_total=Decimal("480.00"), customer_name="Asha", customer_phone="+919999999999",
            customer_telegram_chat_id=chat, resolution_confidence=Decimal("0.9200"),
            created_at=T0 + timedelta(minutes=minutes), updated_at=T0 + timedelta(minutes=minutes),
        )

    async def _insert(db):
        db.add_all([
            User(id=ids.owner, name="Owner", email="owner@t.test", password_hash="x"),
            User(id=ids.foreign, name="Foreign", email="foreign@t.test", password_hash="x"),
            Agent(id=ids.agent, user_id=ids.owner, name="Dhaba", business_type="restaurant",
                  active_version=3, telegram_owner_chat_id="111",
                  webhook_url="https://hooks.example.com/voxera", webhook_secret="whsec_abcdef1234567890"),
            Agent(id=ids.foreign_agent, user_id=ids.foreign, name="Other"),
            CatalogItem(id=ids.item, agent_id=ids.agent, owner_id=ids.owner, name="Mutton Biryani",
                        category="mains", price=Decimal("240.00"), in_stock=True,
                        variants=[{"label": "Half", "price": 120}], aliases=["biryani"]),
            ServiceSlot(id=ids.slot, agent_id=ids.agent, owner_id=ids.owner, slot_label="6pm", capacity=2),
            _order(ids.order_pending, ids.code_pending, "pending_owner", 0, chat="999"),
            _order(ids.order_accepted, ids.code_accepted, "accepted", 1),
            _order(ids.order_rejected, ids.code_rejected, "rejected", 2),
            _order(ids.order_unlinked, ids.code_unlinked, "pending_owner", 3),
        ])

    _write(env, _insert)
    return ids


# ---------------------------------------------------------------- tenant isolation
def test_foreign_user_gets_404_on_every_owner_endpoint(env, seeded):
    foreign = _bearer(seeded.foreign)
    base = f"/api/agents/{seeded.agent}/ops"
    assert env.client.get(f"{base}/overview", headers=foreign).status_code == 404
    assert env.client.patch(f"{base}/orders/{seeded.order_pending}/status",
                            json={"status": "accepted"}, headers=foreign).status_code == 404
    assert env.client.patch(f"{base}/catalog/{seeded.item}/stock",
                            json={"in_stock": False}, headers=foreign).status_code == 404
    assert env.client.put(f"{base}/integrations", json={"webhook_url": "https://evil.example"},
                          headers=foreign).status_code == 404
    assert env.client.get(f"{base}/stream", params={"token": _token(seeded.foreign)}).status_code == 404
    owner_view = env.client.get(f"{base}/overview", headers=_bearer(seeded.owner)).json()
    assert owner_view["agent"]["webhook_url"] == "https://hooks.example.com/voxera"
    assert owner_view["counts"]["pending_owner"] == 2


# ---------------------------------------------------------------- overview
def test_overview_counts_orders_catalog_and_masked_secret(env, seeded):
    r = env.client.get(f"/api/agents/{seeded.agent}/ops/overview", headers=_bearer(seeded.owner))
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["counts"] == {"pending_owner": 2, "accepted": 1, "ready": 0,
                              "rejected": 1, "completed": 0, "total": 4}
    assert [o["id"] for o in body["orders"]] == [
        seeded.order_unlinked, seeded.order_rejected, seeded.order_accepted, seeded.order_pending]
    assert body["orders"][3]["customer_tracking_url"].endswith(f"?start=or_{seeded.code_pending}")
    assert body["agent"]["webhook_secret_masked"] == "whsec_****7890"
    assert "webhook_secret" not in body["agent"]
    assert body["agent"]["telegram_linked"] is True and body["agent"]["webhook_configured"] is True
    assert body["agent"]["active_version"] == 3
    assert body["catalog_items"][0]["name"] == "Mutton Biryani"
    assert body["service_slots"][0]["slot_label"] == "6pm"


# ---------------------------------------------------------------- order status
def test_status_happy_path_pending_to_completed(env, seeded):
    url = f"/api/agents/{seeded.agent}/ops/orders/{seeded.order_pending}/status"
    for target in ("accepted", "ready", "completed"):
        r = env.client.patch(url, json={"status": target}, headers=_bearer(seeded.owner))
        assert r.status_code == 200, r.text
        assert r.json()["status"] == target
    channels = _outbox_channels(env, seeded.order_pending)
    assert channels.count("telegram_customer") == 3
    assert channels.count("webhook") == 3


def test_status_enqueues_by_link_state_and_publishes_sse(env, seeded, monkeypatch):
    events = _spy_publish(monkeypatch)
    h = _bearer(seeded.owner)
    linked = env.client.patch(f"/api/agents/{seeded.agent}/ops/orders/{seeded.order_pending}/status",
                              json={"status": "accepted"}, headers=h)
    assert linked.json()["outbox_enqueued"] == 2
    assert sorted(_outbox_channels(env, seeded.order_pending)) == ["telegram_customer", "webhook"]
    unlinked = env.client.patch(f"/api/agents/{seeded.agent}/ops/orders/{seeded.order_unlinked}/status",
                                json={"status": "accepted"}, headers=h)
    assert unlinked.json()["outbox_enqueued"] == 1  # no Telegram chat -> webhook only
    assert events[0][0] == seeded.agent
    assert events[0][1] == "order.status_updated"
    assert events[0][2]["status"] == "accepted" and events[0][2]["previous_status"] == "pending_owner"


def test_status_invalid_transition_returns_409(env, seeded):
    r = env.client.patch(f"/api/agents/{seeded.agent}/ops/orders/{seeded.order_rejected}/status",
                         json={"status": "accepted"}, headers=_bearer(seeded.owner))
    assert r.status_code == 409


# ---------------------------------------------------------------- catalog stock
def test_stock_toggle_patches_cache_in_place_and_publishes(env, seeded, monkeypatch):
    events = _spy_publish(monkeypatch)
    snapshot = catalog_cache.AgentCatalogSnapshot(agent_id=seeded.agent, items=[
        catalog_cache.CatalogItemSnapshot(id=seeded.item, name="Mutton Biryani", category="mains",
                                          price=Decimal("240.00"), in_stock=True)])
    catalog_cache._seed_cache_for_tests(snapshot)
    r = env.client.patch(f"/api/agents/{seeded.agent}/ops/catalog/{seeded.item}/stock",
                         json={"in_stock": False}, headers=_bearer(seeded.owner))
    assert r.status_code == 200, r.text
    assert catalog_cache._CACHE[seeded.agent] is snapshot  # warm entry kept, not evicted
    assert snapshot.item_by_id(seeded.item).in_stock is False
    assert _one(env, CatalogItem, seeded.item).in_stock is False
    assert events == [(seeded.agent, "catalog.stock_updated",
                       {"item_id": seeded.item, "name": "Mutton Biryani", "in_stock": False})]


# ---------------------------------------------------------------- integrations
def test_integrations_rejects_non_http_url_422(env, seeded):
    r = env.client.put(f"/api/agents/{seeded.agent}/ops/integrations",
                       json={"webhook_url": "ftp://bad"}, headers=_bearer(seeded.owner))
    assert r.status_code == 422


def test_integrations_autogenerates_secret_once_on_first_url_save(env, seeded):
    fresh = str(uuid.uuid4())
    _write(env, _bare_agent(fresh, seeded.owner))
    url = f"/api/agents/{fresh}/ops/integrations"
    h = _bearer(seeded.owner)
    first = env.client.put(url, json={"webhook_url": "https://shop.example.com/hook"}, headers=h).json()
    assert first["webhook_secret_once"].startswith("whsec_")
    assert len(first["webhook_secret_once"]) == len("whsec_") + 48
    assert first["webhook_secret_masked"] == "whsec_****" + first["webhook_secret_once"][-4:]
    second = env.client.put(url, json={"webhook_url": "https://shop.example.com/hook"}, headers=h).json()
    assert second["webhook_secret_once"] is None  # shown once, never again


def test_integrations_rotate_returns_new_secret_and_keeps_url(env, seeded):
    r = env.client.put(f"/api/agents/{seeded.agent}/ops/integrations",
                       json={"rotate_webhook_secret": True}, headers=_bearer(seeded.owner))
    body = r.json()
    assert body["webhook_secret_once"].startswith("whsec_")
    assert body["webhook_secret_once"] != "whsec_abcdef1234567890"
    assert body["webhook_url"] == "https://hooks.example.com/voxera"  # omitted url is left alone
    assert body["webhook_secret_masked"] == "whsec_****" + body["webhook_secret_once"][-4:]


def test_integrations_null_clears_webhook_url(env, seeded):
    r = env.client.put(f"/api/agents/{seeded.agent}/ops/integrations",
                       json={"webhook_url": None}, headers=_bearer(seeded.owner))
    body = r.json()
    assert body["webhook_url"] is None
    assert body["webhook_configured"] is False
    assert body["webhook_secret_once"] is None


# ---------------------------------------------------------------- public receipt
def test_public_receipt_exposes_only_safe_fields(env, seeded):
    r = env.client.get(f"/api/public/orders/{seeded.code_pending}")  # no auth header
    assert r.status_code == 200, r.text
    body = r.json()
    assert set(body) == {"public_code", "status", "order_type", "items_json", "verified_total",
                         "customer_name", "telegram_tracking_linked", "telegram_tracking_url",
                         "created_at", "updated_at"}
    for leaked in ("owner_id", "session_id", "customer_phone", "customer_telegram_chat_id", "agent_id"):
        assert leaked not in body
    assert body["telegram_tracking_linked"] is True
    assert env.client.get("/api/public/orders/VX-NOPE").status_code == 404


# ---------------------------------------------------------------- stream
def test_stream_rejects_missing_or_bad_token_401(env, seeded):
    url = f"/api/agents/{seeded.agent}/ops/stream"
    assert env.client.get(url).status_code == 401
    assert env.client.get(url, params={"token": "not-a-jwt"}).status_code == 401
    forged = jwt.encode({"sub": seeded.owner}, WRONG_SECRET, algorithm="HS256")
    assert env.client.get(url, params={"token": forged}).status_code == 401


def test_stream_emits_connected_frame_with_accel_buffering_header(env, seeded):
    # TestClient buffers whole responses, so an endpoint that streams forever is driven directly.
    async def _go(db):
        resp = await ops_mod.ops_stream(agent_id=seeded.agent, token=_token(seeded.owner),
                                        authorization=None, db=db)
        assert resp.headers["X-Accel-Buffering"] == "no"
        assert resp.headers["Cache-Control"] == "no-cache"
        assert resp.media_type == "text/event-stream"
        first = await resp.body_iterator.__anext__()
        await resp.body_iterator.aclose()
        return first

    first = _run(env, _go)
    assert first.startswith("event: connected\n")
    assert '"active_version":3' in first


# ---------------------------------------------------------------- ops_sse unit tests
def test_ops_sse_subscribe_publish_delivers_frames():
    async def _go():
        async with ops_sse.subscribe("agent-a") as queue:
            assert ops_sse.publish("agent-a", "order.created", {"n": 1}) == 1
            assert ops_sse.publish("agent-b", "order.created", {"n": 2}) == 0
            return await asyncio.wait_for(queue.get(), 1)

    frame = asyncio.run(_go())
    assert frame == 'event: order.created\ndata: {"n":1}\n\n'
    assert ops_sse.subscriber_count("agent-a") == 0  # cleaned up on exit


def test_ops_sse_slow_consumer_drops_oldest_without_blocking():
    async def _go():
        async with ops_sse.subscribe("agent-slow") as queue:
            for n in range(ops_sse.QUEUE_MAXSIZE + 10):
                assert ops_sse.publish("agent-slow", "tick", {"n": n}) == 1  # never blocks
            assert queue.qsize() == ops_sse.QUEUE_MAXSIZE
            return await queue.get()

    first = asyncio.run(_go())
    assert '"n":10}' in first  # frames 0..9 were shed; the oldest survivor is frame 10


def test_register_listener_bridges_owner_dashboard_into_sse(monkeypatch):
    monkeypatch.setattr(od, "_OWNER_DASHBOARD_LISTENERS", [])
    events = _spy_publish(monkeypatch)
    ops_sse.register_ops_sse_listener()
    ops_sse.register_ops_sse_listener()  # idempotent
    assert od._OWNER_DASHBOARD_LISTENERS == [ops_sse._owner_dashboard_listener]
    payload = {"event": "order.sla_escalated", "agent_id": "agent-a", "order_id": "o-1",
               "public_code": "VX-9", "wait_seconds": 95}
    routed = SimpleNamespace(row=SimpleNamespace(payload_json=payload))
    unrouted = SimpleNamespace(row=SimpleNamespace(payload_json={"event": "order.created", "order_id": "o-2"}))
    assert asyncio.run(od._handle_owner_dashboard(routed)).success is True
    assert asyncio.run(od._handle_owner_dashboard(unrouted)).success is True
    assert events == [("agent-a", "order.sla_escalated", payload)]  # no agent_id -> never broadcast


def test_subscriber_limit_is_enforced_per_agent():
    async def _go():
        async with contextlib.AsyncExitStack() as stack:
            for _ in range(ops_sse.MAX_SUBSCRIBERS_PER_AGENT):
                await stack.enter_async_context(ops_sse.subscribe("agent-cap"))
            with pytest.raises(ops_sse.SubscriberLimitReached):
                async with ops_sse.subscribe("agent-cap"):
                    pass
            return ops_sse.subscriber_count("agent-cap")

    assert asyncio.run(_go()) == ops_sse.MAX_SUBSCRIBERS_PER_AGENT


def test_format_sse_produces_valid_single_line_frame():
    data = {"item_id": "i1", "in_stock": False, "note": "line one\nline two"}
    frame = ops_sse.format_sse("catalog.stock_updated", data)
    lines = frame.split("\n")
    assert lines[0] == "event: catalog.stock_updated"
    assert lines[1].startswith("data: ")
    assert json.loads(lines[1][len("data: "):]) == data
    assert frame.endswith("\n\n")
