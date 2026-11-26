"""
Phase 3B unit/API tests: deep-link tokens, link endpoints, webhook state machine,
and the telegram_owner/telegram_customer outbox handlers.

0 LLM calls, 0 live network calls (httpx.MockTransport + monkeypatched Telegram
calls only), in-memory/temp-file aiosqlite, FastAPI TestClient.
"""
from __future__ import annotations

import asyncio
import os
import tempfile
import types
import uuid
from typing import Any, Dict

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from backend.database import Base, get_db
from backend.models import Agent, NotificationOutbox, OrderBooking, User
from backend.routers import telegram_router
from backend.services import outbox_dispatcher as od
from backend.services import telegram_bot
from backend.services.auth_service import get_current_user

def run(coro):
    return asyncio.run(coro)

# ----------------------------------------------------------------------------
# In-memory session helper (for plain async tests: tokens, outbox handlers)
# ----------------------------------------------------------------------------

_ENGINES_TO_DISPOSE: list = []

async def _make_session() -> AsyncSession:
    engine = create_async_engine("sqlite+aiosqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    _ENGINES_TO_DISPOSE.append(engine)
    return async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)()

@pytest.fixture(autouse=True)
def _dispose_engines_after_test():
    yield
    while _ENGINES_TO_DISPOSE:
        run(_ENGINES_TO_DISPOSE.pop().dispose())

async def _seed(db: AsyncSession, **opts) -> Dict[str, Any]:
    owner = User(id=str(uuid.uuid4()), name="Owner", email=f"{uuid.uuid4()}@voxera.test", password_hash="x")
    db.add(owner)
    agent = Agent(id=str(uuid.uuid4()), user_id=owner.id, name="Test Agent",
                  webhook_url=opts.get("webhook_url"), telegram_owner_chat_id=opts.get("telegram_owner_chat_id"))
    db.add(agent)
    await db.flush()
    data = {"owner_id": owner.id, "agent_id": agent.id}
    if opts.get("with_order", True):
        order = OrderBooking(id=str(uuid.uuid4()), public_code=f"VX-{uuid.uuid4().hex[:4]}", agent_id=agent.id,
                             owner_id=owner.id, session_id="s1", idempotency_key=str(uuid.uuid4()), order_type="order",
                             items_json=[{"name": "Thali", "qty": 1}], verified_total="199.00", customer_name="Priya",
                             status=opts.get("order_status", "pending_owner"),
                             customer_telegram_chat_id=opts.get("customer_chat_id"))
        db.add(order)
        await db.flush()
        data["order_id"] = order.id
        data["public_code"] = order.public_code
    await db.commit()
    return data

def _client_for(handler) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))

# ----------------------------------------------------------------------------
# File-backed DB helper (for FastAPI TestClient tests -- a separate engine is
# opened per request inside the portal thread, so a shared on-disk file avoids
# any cross-event-loop SQLite connection issues).
# ----------------------------------------------------------------------------

def _db_url(path: str) -> str:
    return f"sqlite+aiosqlite:///{path}"

def make_db(tmp_path) -> str:
    path = str(tmp_path / f"{uuid.uuid4().hex}.db")

    async def _create():
        engine = create_async_engine(_db_url(path), connect_args={"check_same_thread": False})
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        await engine.dispose()

    run(_create())
    return path

async def _with_db(path: str, fn):
    engine = create_async_engine(_db_url(path), connect_args={"check_same_thread": False})
    factory = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
    async with factory() as session:
        result = await fn(session)
    await engine.dispose()
    return result

def seed(path: str, **opts) -> Dict[str, Any]:
    return run(_with_db(path, lambda s: _seed(s, **opts)))

def query(path: str, fn):
    return run(_with_db(path, fn))

def make_app(path: str, user_id: str) -> TestClient:
    app = FastAPI()
    app.include_router(telegram_router.router)

    async def _override_get_db():
        engine = create_async_engine(_db_url(path), connect_args={"check_same_thread": False})
        factory = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
        async with factory() as session:
            try:
                yield session
            finally:
                await engine.dispose()

    app.dependency_overrides[get_db] = _override_get_db
    app.dependency_overrides[get_current_user] = lambda: types.SimpleNamespace(id=user_id)
    return TestClient(app)

def _patch_telegram(monkeypatch) -> Dict[str, list]:
    calls: Dict[str, list] = {"send": [], "answer": [], "edit": []}

    async def fake_send(chat_id, text, reply_markup=None, http_client=None):
        calls["send"].append({"chat_id": chat_id, "text": text, "reply_markup": reply_markup})
        return httpx.Response(200, request=httpx.Request("POST", "https://t.me/x"))

    async def fake_answer(callback_query_id, text, http_client=None):
        calls["answer"].append({"id": callback_query_id, "text": text})
        return httpx.Response(200, request=httpx.Request("POST", "https://t.me/x"))

    async def fake_edit(chat_id, message_id, reply_markup=None, http_client=None):
        calls["edit"].append({"chat_id": chat_id, "message_id": message_id, "reply_markup": reply_markup})
        return httpx.Response(200, request=httpx.Request("POST", "https://t.me/x"))

    monkeypatch.setattr(telegram_bot, "send_telegram_message", fake_send)
    monkeypatch.setattr(telegram_bot, "answer_callback_query", fake_answer)
    monkeypatch.setattr(telegram_bot, "edit_message_reply_markup", fake_edit)
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "test-token")
    return calls

# ----------------------------------------------------------------------------
# 1-3: signed owner deep-link tokens
# ----------------------------------------------------------------------------

def test_owner_token_roundtrip(monkeypatch):
    monkeypatch.setenv("TELEGRAM_WEBHOOK_SECRET", "unit-test-secret-value-1")
    agent_id, owner_id = str(uuid.uuid4()), str(uuid.uuid4())
    token = telegram_bot.create_owner_link_token(agent_id, owner_id)
    assert telegram_bot.verify_owner_link_token(token) == (agent_id, owner_id)

def test_owner_token_fits_telegram_64_char_limit(monkeypatch):
    monkeypatch.setenv("TELEGRAM_WEBHOOK_SECRET", "unit-test-secret-value-1")
    token = telegram_bot.create_owner_link_token(str(uuid.uuid4()), str(uuid.uuid4()))
    assert len(token) + len("ow_") <= 64

def test_owner_token_rejects_tampered_and_expired(monkeypatch):
    monkeypatch.setenv("TELEGRAM_WEBHOOK_SECRET", "unit-test-secret-value-1")
    agent_id, owner_id = str(uuid.uuid4()), str(uuid.uuid4())
    token = telegram_bot.create_owner_link_token(agent_id, owner_id)
    tampered = token[:-1] + ("A" if token[-1] != "A" else "B")
    with pytest.raises(ValueError):
        telegram_bot.verify_owner_link_token(tampered)
    expired = telegram_bot.create_owner_link_token(agent_id, owner_id, ttl_seconds=-10)
    with pytest.raises(ValueError):
        telegram_bot.verify_owner_link_token(expired)

# ----------------------------------------------------------------------------
# 4-7: link management endpoints
# ----------------------------------------------------------------------------

def test_get_link_returns_deep_link_and_status(monkeypatch, tmp_path):
    monkeypatch.setenv("TELEGRAM_WEBHOOK_SECRET", "unit-test-secret-value-1")
    path = make_db(tmp_path)
    ids = seed(path, telegram_owner_chat_id=None)
    client = make_app(path, ids["owner_id"])
    resp = client.get(f"/api/agents/{ids['agent_id']}/telegram/link")
    assert resp.status_code == 200
    body = resp.json()
    assert body["linked"] is False and body["chat_id_masked"] is None
    assert body["deep_link_url"].startswith(f"https://t.me/{telegram_bot.bot_username()}?start=ow_")

def test_get_link_tenant_check_404_for_foreign_user(tmp_path):
    path = make_db(tmp_path)
    ids = seed(path)
    client = make_app(path, str(uuid.uuid4()))
    resp = client.get(f"/api/agents/{ids['agent_id']}/telegram/link")
    assert resp.status_code == 404

def test_delete_link_clears_chat_id(tmp_path):
    path = make_db(tmp_path)
    ids = seed(path, telegram_owner_chat_id="55512345")
    client = make_app(path, ids["owner_id"])
    resp = client.delete(f"/api/agents/{ids['agent_id']}/telegram/link")
    assert resp.status_code == 200 and resp.json() == {"linked": False}
    chat_id = query(path, lambda s: _get_agent_chat_id(s, ids["agent_id"]))
    assert chat_id is None

def test_delete_link_tenant_check_404_for_foreign_user(tmp_path):
    path = make_db(tmp_path)
    ids = seed(path, telegram_owner_chat_id="55512345")
    client = make_app(path, str(uuid.uuid4()))
    resp = client.delete(f"/api/agents/{ids['agent_id']}/telegram/link")
    assert resp.status_code == 404

async def _get_agent_chat_id(session, agent_id):
    from sqlalchemy import select
    row = (await session.execute(select(Agent).where(Agent.id == agent_id))).scalar_one()
    return row.telegram_owner_chat_id

async def _get_order_state(session, order_id):
    from sqlalchemy import select
    order = (await session.execute(select(OrderBooking).where(OrderBooking.id == order_id))).scalar_one()
    outbox = (await session.execute(select(NotificationOutbox).where(NotificationOutbox.order_id == order_id))).scalars().all()
    return {"status": order.status, "customer_telegram_chat_id": order.customer_telegram_chat_id,
            "channels": sorted(r.channel for r in outbox)}

# ----------------------------------------------------------------------------
# 8-9: webhook secret guard + /start binding
# ----------------------------------------------------------------------------

def test_webhook_secret_mismatch_403(tmp_path):
    path = make_db(tmp_path)
    os.environ["TELEGRAM_WEBHOOK_SECRET"] = "right-secret-value-123"
    try:
        client = make_app(path, str(uuid.uuid4()))
        resp = client.post("/api/telegram/webhook", json={"message": {}},
                           headers={"X-Telegram-Bot-Api-Secret-Token": "wrong"})
        assert resp.status_code == 403
    finally:
        os.environ.pop("TELEGRAM_WEBHOOK_SECRET", None)

def test_webhook_start_ow_binds_owner_chat_id(monkeypatch, tmp_path):
    monkeypatch.setenv("TELEGRAM_WEBHOOK_SECRET", "unit-test-secret-value-1")
    _patch_telegram(monkeypatch)
    path = make_db(tmp_path)
    ids = seed(path, telegram_owner_chat_id=None)
    token = telegram_bot.create_owner_link_token(ids["agent_id"], ids["owner_id"])
    client = make_app(path, ids["owner_id"])
    resp = client.post("/api/telegram/webhook",
                       json={"message": {"chat": {"id": 9001}, "text": f"/start ow_{token}"}},
                       headers={"X-Telegram-Bot-Api-Secret-Token": "unit-test-secret-value-1"})
    assert resp.status_code == 200
    assert query(path, lambda s: _get_agent_chat_id(s, ids["agent_id"])) == "9001"

def test_webhook_start_or_binds_customer_and_sends_status(monkeypatch, tmp_path):
    calls = _patch_telegram(monkeypatch)
    path = make_db(tmp_path)
    ids = seed(path, order_status="pending_owner")
    client = make_app(path, ids["owner_id"])
    resp = client.post("/api/telegram/webhook",
                       json={"message": {"chat": {"id": 7777}, "text": f"/start or_{ids['public_code']}"}})
    assert resp.status_code == 200
    state = query(path, lambda s: _get_order_state(s, ids["order_id"]))
    assert state["customer_telegram_chat_id"] == "7777"
    assert len(calls["send"]) == 1 and ids["public_code"] in calls["send"][0]["text"]

# ----------------------------------------------------------------------------
# 10-14: callback_query state machine
# ----------------------------------------------------------------------------

def _callback_payload(callback_id: str, chat_id: int, action: str, order_id: str, message_id: int = 555) -> Dict[str, Any]:
    return {"callback_query": {"id": callback_id, "from": {"id": chat_id},
                               "data": f"cb:{action}:{order_id}", "message": {"message_id": message_id}}}

def test_callback_accept_transitions_and_enqueues_outbox_rows(monkeypatch, tmp_path):
    calls = _patch_telegram(monkeypatch)
    path = make_db(tmp_path)
    ids = seed(path, telegram_owner_chat_id="1001", webhook_url="https://example.test/hook", customer_chat_id="7777")
    client = make_app(path, ids["owner_id"])
    resp = client.post("/api/telegram/webhook", json=_callback_payload("cb1", 1001, "accept", ids["order_id"]))
    assert resp.status_code == 200
    state = query(path, lambda s: _get_order_state(s, ids["order_id"]))
    assert state["status"] == "accepted"
    assert state["channels"] == ["owner_dashboard", "telegram_customer", "webhook"]
    assert "accepted" in calls["answer"][0]["text"]
    assert calls["edit"][0]["reply_markup"]["inline_keyboard"][0][0]["text"] == "Mark Ready"

def test_callback_ready_transitions_and_clears_buttons(monkeypatch, tmp_path):
    calls = _patch_telegram(monkeypatch)
    path = make_db(tmp_path)
    ids = seed(path, telegram_owner_chat_id="1001", order_status="accepted")
    client = make_app(path, ids["owner_id"])
    resp = client.post("/api/telegram/webhook", json=_callback_payload("cb2", 1001, "ready", ids["order_id"]))
    assert resp.status_code == 200
    assert query(path, lambda s: _get_order_state(s, ids["order_id"]))["status"] == "ready"
    assert calls["edit"][0]["reply_markup"] is None

def test_callback_reject_transitions(monkeypatch, tmp_path):
    _patch_telegram(monkeypatch)
    path = make_db(tmp_path)
    ids = seed(path, telegram_owner_chat_id="1001", order_status="pending_owner")
    client = make_app(path, ids["owner_id"])
    resp = client.post("/api/telegram/webhook", json=_callback_payload("cb3", 1001, "reject", ids["order_id"]))
    assert resp.status_code == 200
    assert query(path, lambda s: _get_order_state(s, ids["order_id"]))["status"] == "rejected"

def test_callback_unauthorized_chat_zero_mutation(monkeypatch, tmp_path):
    calls = _patch_telegram(monkeypatch)
    path = make_db(tmp_path)
    ids = seed(path, telegram_owner_chat_id="1001", order_status="pending_owner")
    client = make_app(path, ids["owner_id"])
    resp = client.post("/api/telegram/webhook", json=_callback_payload("cb4", 9999, "accept", ids["order_id"]))
    assert resp.status_code == 200
    state = query(path, lambda s: _get_order_state(s, ids["order_id"]))
    assert state["status"] == "pending_owner" and state["channels"] == []
    assert calls["answer"][0]["text"] == "Unauthorized"

def test_callback_duplicate_click_is_noop(monkeypatch, tmp_path):
    calls = _patch_telegram(monkeypatch)
    path = make_db(tmp_path)
    ids = seed(path, telegram_owner_chat_id="1001", order_status="accepted")
    client = make_app(path, ids["owner_id"])
    resp = client.post("/api/telegram/webhook", json=_callback_payload("cb5", 1001, "accept", ids["order_id"]))
    assert resp.status_code == 200
    state = query(path, lambda s: _get_order_state(s, ids["order_id"]))
    assert state["status"] == "accepted" and state["channels"] == []
    assert calls["answer"][0]["text"] == "Order is already accepted"

# ----------------------------------------------------------------------------
# 15-16: Task 3A outbox channel handlers
# ----------------------------------------------------------------------------

def test_outbox_telegram_owner_handler_formats_card_with_buttons(monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "test-token")
    telegram_bot.register_telegram_handlers()
    try:
        async def body():
            db = await _make_session()
            ids = await _seed(db, telegram_owner_chat_id="1001")
            row = NotificationOutbox(id=str(uuid.uuid4()), agent_id=ids["agent_id"], owner_id=ids["owner_id"],
                                     order_id=ids["order_id"], channel="telegram_owner",
                                     payload_json={"event": "order.sla_escalated", "public_code": ids["public_code"]},
                                     status="pending", attempts=0)
            db.add(row)
            await db.flush()
            captured = {}

            def handler(request: httpx.Request) -> httpx.Response:
                captured["body"] = request.content
                return httpx.Response(200)

            stats = await od.dispatch_pending_batch(db, http_client=_client_for(handler))
            assert stats.sent == 1
            import json
            sent = json.loads(captured["body"])
            assert "URGENT" in sent["text"]
            assert sent["reply_markup"]["inline_keyboard"][0][0]["text"] == "Accept"

        run(body())
    finally:
        od._CHANNEL_HANDLERS.pop("telegram_owner", None)
        od._CHANNEL_HANDLERS.pop("telegram_customer", None)

def test_outbox_telegram_owner_handler_formats_normal_card(monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "test-token")
    telegram_bot.register_telegram_handlers()
    try:
        async def body():
            db = await _make_session()
            ids = await _seed(db, telegram_owner_chat_id="1001")
            row = NotificationOutbox(id=str(uuid.uuid4()), agent_id=ids["agent_id"], owner_id=ids["owner_id"],
                                     order_id=ids["order_id"], channel="telegram_owner",
                                     payload_json={"event": "order.created", "public_code": ids["public_code"]},
                                     status="pending", attempts=0)
            db.add(row)
            await db.flush()
            captured = {}

            def handler(request: httpx.Request) -> httpx.Response:
                captured["body"] = request.content
                return httpx.Response(200)

            stats = await od.dispatch_pending_batch(db, http_client=_client_for(handler))
            assert stats.sent == 1
            import json
            sent = json.loads(captured["body"])
            assert "URGENT" not in sent["text"]
            assert ids["public_code"] in sent["text"]
            assert sent["reply_markup"]["inline_keyboard"][1][0]["text"] == "Reject"

        run(body())
    finally:
        od._CHANNEL_HANDLERS.pop("telegram_owner", None)
        od._CHANNEL_HANDLERS.pop("telegram_customer", None)

def test_outbox_telegram_customer_handler_skip_when_unlinked(monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "test-token")
    telegram_bot.register_telegram_handlers()
    try:
        async def body():
            db = await _make_session()
            ids = await _seed(db, customer_chat_id=None)
            row = NotificationOutbox(id=str(uuid.uuid4()), agent_id=ids["agent_id"], owner_id=ids["owner_id"],
                                     order_id=ids["order_id"], channel="telegram_customer",
                                     payload_json={"event": "order.status_updated", "status": "accepted"},
                                     status="pending", attempts=0)
            db.add(row)
            await db.flush()
            stats = await od.dispatch_pending_batch(db)
            assert stats.sent == 1
            await db.refresh(row)
            assert row.http_status == 204

        run(body())
    finally:
        od._CHANNEL_HANDLERS.pop("telegram_owner", None)
        od._CHANNEL_HANDLERS.pop("telegram_customer", None)
