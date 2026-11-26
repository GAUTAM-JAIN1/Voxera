"""Phase 4 dev_router tests: 0 LLM calls, 0 live network (httpx.MockTransport), in-memory aiosqlite."""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from backend.database import Base, get_db
from backend.models import Agent, CallTrace, NotificationOutbox, User
from backend.routers.dev_router import dev_router, get_replay_client
from backend.services.auth_service import get_current_user

T0 = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)
HOOK = "https://hook.test/voxera"


def _trace(i, stt, llm, tool, tts, guard=False, state="ORDERING"):
    return CallTrace(agent_id="a1", owner_id="u1", session_id="s1", turn_index=i, stt_ms=stt, llm_ms=llm,
                     tool_ms=tool, tts_ms=tts, fsm_state=state, guard_triggered=guard,
                     tools_called_json=[{"tool": "lookup_item"}], created_at=T0 + timedelta(minutes=i))


def _ob(oid, minutes, channel="webhook", agent="a1"):
    return NotificationOutbox(id=oid, agent_id=agent, owner_id="u1", order_id="o1", channel=channel,
                              payload_json={"event": "order.created", "n": minutes},
                              created_at=T0 + timedelta(minutes=minutes))


@pytest.fixture()
def env():
    engine = create_async_engine("sqlite+aiosqlite://", poolclass=StaticPool,
                                 connect_args={"check_same_thread": False})

    async def _init():
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)

    asyncio.run(_init())
    sf = async_sessionmaker(engine, expire_on_commit=False)
    state, seen = {"uid": "u1"}, []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        return httpx.Response(200, json={"ok": True})

    async def _db():
        async with sf() as s:
            yield s

    async def _client():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
            yield c

    app = FastAPI()
    app.include_router(dev_router)
    app.dependency_overrides[get_db] = _db
    app.dependency_overrides[get_replay_client] = _client
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(id=state["uid"])

    async def _add(*objs):
        async with sf() as s:
            s.add_all(objs)
            await s.commit()

    seed = lambda *o: asyncio.run(_add(*o))  # noqa: E731
    seed(User(id="u1", name="One", email="1@t.co", password_hash="x"),
         User(id="u2", name="Two", email="2@t.co", password_hash="x"))
    seed(Agent(id="a1", user_id="u1", name="Spice Hub", webhook_url=HOOK, webhook_secret="s3cret"),
         Agent(id="a1b", user_id="u1", name="Second"), Agent(id="a2", user_id="u2", name="Foreign"))
    yield SimpleNamespace(c=TestClient(app), seed=seed, seen=seen, as_user=lambda uid: state.update(uid=uid))
    asyncio.run(engine.dispose())


def test_traces_foreign_and_missing_404(env):
    env.as_user("u2")
    assert env.c.get("/api/agents/a1/dev/traces").status_code == 404
    env.as_user("u1")
    assert env.c.get("/api/agents/nope/dev/traces").status_code == 404


def test_webhooks_foreign_404(env):
    env.as_user("u2")
    assert env.c.get("/api/agents/a1/dev/webhooks").status_code == 404


def test_replay_foreign_404(env):
    env.seed(_ob("r1", 1))
    env.as_user("u2")
    assert env.c.post("/api/agents/a1/dev/webhooks/r1/replay").status_code == 404
    assert env.seen == []


def test_embed_foreign_404(env):
    env.as_user("u2")
    assert env.c.get("/api/agents/a1/dev/embed").status_code == 404


def test_traces_summary_and_order(env):
    env.seed(_trace(0, 100, 400, 50, 50), _trace(1, 200, 600, 150, 50, guard=True),
             _trace(2, 300, 800, 100, 100, guard=True))
    body = env.c.get("/api/agents/a1/dev/traces?limit=30").json()
    s = body["summary"]
    assert [t["turn_index"] for t in body["traces"]] == [2, 1, 0]
    assert (s["total_traces"], s["avg_stt_ms"], s["avg_llm_ms"], s["avg_tool_ms"]) == (3, 200.0, 600.0, 100.0)
    assert s["avg_total_ms"] == pytest.approx(966.7, abs=0.1)
    assert s["guard_triggers_count"] == 2
    assert body["traces"][0]["tools_called_json"] == [{"tool": "lookup_item"}]
    assert len(env.c.get("/api/agents/a1/dev/traces?limit=0").json()["traces"]) == 1  # clamped to 1


def test_traces_empty(env):
    body = env.c.get("/api/agents/a1/dev/traces").json()
    assert body["traces"] == [] and body["summary"]["total_traces"] == 0
    assert body["summary"]["avg_total_ms"] == 0 and body["summary"]["guard_triggers_count"] == 0


def test_webhooks_newest_first_and_no_secret_leak(env):
    env.seed(_ob("r1", 1), _ob("r2", 5), _ob("r3", 3))
    res = env.c.get("/api/agents/a1/dev/webhooks")
    body = res.json()
    assert [d["id"] for d in body["deliveries"]] == ["r2", "r3", "r1"]
    assert body["webhook_url"] == HOOK and body["webhook_configured"] is True
    assert "s3cret" not in res.text


def test_webhooks_channel_filter(env):
    env.seed(_ob("w1", 1), _ob("d1", 2, channel="owner_dashboard"), _ob("w2", 3))
    ids = [d["id"] for d in env.c.get("/api/agents/a1/dev/webhooks?channel=webhook").json()["deliveries"]]
    assert ids == ["w2", "w1"]


def test_replay_success(env):
    env.seed(_ob("r1", 1))
    res = env.c.post("/api/agents/a1/dev/webhooks/r1/replay")
    body = res.json()
    assert res.status_code == 200
    assert body["outbox_id"] == "r1" and body["status"] == "sent" and body["http_status"] == 200
    assert body["signature"].startswith("sha256=") and body["latency_ms"] >= 0
    assert len(env.seen) == 1 and str(env.seen[0].url) == HOOK
    assert env.seen[0].headers["x-voxera-signature"].startswith("sha256=")
    assert env.c.get("/api/agents/a1/dev/webhooks").json()["deliveries"][0]["attempts"] == 1


def test_replay_nonexistent_404(env):
    assert env.c.post("/api/agents/a1/dev/webhooks/ghost/replay").status_code == 404


def test_replay_cross_agent_404(env):
    env.seed(_ob("x1", 1, agent="a1b"))  # same owner, different agent
    assert env.c.post("/api/agents/a1/dev/webhooks/x1/replay").status_code == 404
    assert env.seen == []


def test_embed_snippets(env):
    body = env.c.get("/api/agents/a1/dev/embed").json()
    assert body["agent_id"] == "a1" and body["agent_name"] == "Spice Hub" and body["webhook_header"] == "X-Voxera-Signature"
    for key in ("widget_html", "curl_voice_turn"):
        assert "a1" in body[key] and "__AID__" not in body[key]
    for key in ("verify_hmac_node", "verify_hmac_python"):
        assert "X-Voxera-Signature" in body[key] and "sha256" in body[key]
