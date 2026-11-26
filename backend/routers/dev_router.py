"""
Phase 4 Developer Console API. Wire with TWO lines in main.py:
    from backend.routers.dev_router import dev_router
    app.include_router(dev_router)

Tenant-scoped exactly like refine_router.py (Agent.user_id == current_user.id -> 404 for missing OR foreign).
0 LLM calls. Replay reuses outbox_dispatcher.replay_outbox_delivery (HMAC signing lives there).
"""
from __future__ import annotations

import html
import os
from dataclasses import asdict
from typing import Any, Dict, List, Optional

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.database import get_db
from backend.models import Agent, CallTrace, NotificationOutbox, User
from backend.services import outbox_dispatcher
from backend.services.auth_service import get_current_user

router = APIRouter(prefix="/api/agents/{agent_id}/dev", tags=["developers"])
dev_router = router  # `from backend.routers.dev_router import dev_router`


async def get_replay_client() -> Optional[httpx.AsyncClient]:
    """None -> dispatcher builds its own client. Tests override this with an httpx.MockTransport client."""
    return None


async def _owned_agent(db: AsyncSession, agent_id: str, user: User) -> Agent:
    agent = (await db.execute(select(Agent).where(Agent.id == agent_id, Agent.user_id == user.id))).scalar_one_or_none()
    if agent is None:
        raise HTTPException(status_code=404, detail="Agent not found")
    return agent


def _iso(dt: Any) -> Optional[str]:
    return dt.isoformat() if dt else None


def _avg(vals: List[int]) -> float:
    return round(sum(vals) / len(vals), 1) if vals else 0.0


def _clamp(limit: int, lo: int = 1, hi: int = 100) -> int:
    return max(lo, min(hi, limit))


@router.get("/traces")
async def get_traces(agent_id: str, limit: int = 30, db: AsyncSession = Depends(get_db),
                     user: User = Depends(get_current_user)) -> Dict[str, Any]:
    await _owned_agent(db, agent_id, user)
    rows = (await db.execute(
        select(CallTrace).where(CallTrace.agent_id == agent_id, CallTrace.owner_id == user.id)
        .order_by(CallTrace.created_at.desc(), CallTrace.turn_index.desc()).limit(_clamp(limit))
    )).scalars().all()
    traces = [{
        "id": t.id, "session_id": t.session_id, "turn_index": t.turn_index,
        "stt_ms": t.stt_ms, "llm_ms": t.llm_ms, "tool_ms": t.tool_ms, "tts_ms": t.tts_ms,
        "total_ms": t.stt_ms + t.llm_ms + t.tool_ms + t.tts_ms,
        "fsm_state": t.fsm_state, "tools_called_json": list(t.tools_called_json or []),
        "guard_triggered": bool(t.guard_triggered), "created_at": _iso(t.created_at),
    } for t in rows]
    return {  # summary covers the returned window (<= limit newest turns)
        "agent_id": agent_id,
        "summary": {
            "total_traces": len(traces),
            "avg_stt_ms": _avg([t["stt_ms"] for t in traces]),
            "avg_llm_ms": _avg([t["llm_ms"] for t in traces]),
            "avg_tool_ms": _avg([t["tool_ms"] for t in traces]),
            "avg_total_ms": _avg([t["total_ms"] for t in traces]),
            "guard_triggers_count": sum(1 for t in traces if t["guard_triggered"]),
        },
        "traces": traces,
    }


@router.get("/webhooks")
async def list_webhooks(agent_id: str, limit: int = 50, channel: Optional[str] = None,
                        db: AsyncSession = Depends(get_db), user: User = Depends(get_current_user)) -> Dict[str, Any]:
    agent = await _owned_agent(db, agent_id, user)
    stmt = select(NotificationOutbox).where(NotificationOutbox.agent_id == agent_id, NotificationOutbox.owner_id == user.id)
    if channel:
        stmt = stmt.where(NotificationOutbox.channel == channel)
    rows = (await db.execute(stmt.order_by(NotificationOutbox.created_at.desc()).limit(_clamp(limit)))).scalars().all()
    return {
        "agent_id": agent_id,
        "webhook_url": agent.webhook_url,  # webhook_secret is never returned
        "webhook_configured": bool(agent.webhook_url),
        "deliveries": [{
            "id": r.id, "order_id": r.order_id, "channel": r.channel, "status": r.status, "attempts": r.attempts,
            "http_status": r.http_status, "last_error": r.last_error, "payload_json": r.payload_json or {},
            "next_retry_at": _iso(r.next_retry_at), "created_at": _iso(r.created_at),
            # notification_outbox has no updated_at column today; falls back to None
            "updated_at": _iso(getattr(r, "updated_at", None)),
        } for r in rows],
    }


@router.post("/webhooks/{outbox_id}/replay")
async def replay_webhook(agent_id: str, outbox_id: str, db: AsyncSession = Depends(get_db),
                         user: User = Depends(get_current_user),
                         client: Optional[httpx.AsyncClient] = Depends(get_replay_client)) -> Dict[str, Any]:
    await _owned_agent(db, agent_id, user)
    row = (await db.execute(select(NotificationOutbox.id).where(
        NotificationOutbox.id == outbox_id, NotificationOutbox.agent_id == agent_id,
        NotificationOutbox.owner_id == user.id))).scalar_one_or_none()
    if row is None:
        raise HTTPException(status_code=404, detail="Delivery not found")
    try:
        result = await outbox_dispatcher.replay_outbox_delivery(db, outbox_id, user.id, http_client=client)
    except LookupError:
        raise HTTPException(status_code=404, detail="Delivery not found")
    out = asdict(result)
    out["latency_ms"] = round(out["latency_ms"], 1)
    return out


_WIDGET = """<div id="voxera-widget" style="font-family:system-ui,sans-serif;max-width:360px">
  <div id="vx-log" style="min-height:80px"></div>
  <input id="vx-in" placeholder="Talk to __NAME__" style="width:70%">
  <button id="vx-go">Send</button>
</div>
<script>
(function () {
  var sid = "web-" + Math.random().toString(36).slice(2), log = document.getElementById("vx-log");
  function add(who, t) { var p = document.createElement("p"); p.textContent = who + ": " + t; log.appendChild(p); }
  document.getElementById("vx-go").onclick = async function () {
    var i = document.getElementById("vx-in"), msg = i.value.trim(); if (!msg) return; i.value = ""; add("You", msg);
    var r = await fetch("__BASE__/api/voice/turn", { method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ agent_id: "__AID__", session_id: sid, user_message: msg }) });
    var d = await r.json(); add("Agent", d.reply || d.detail || "(no reply)");
  };
})();
</script>"""

_CURL = """curl -X POST __BASE__/api/voice/turn \\
  -H "Content-Type: application/json" \\
  -d '{"agent_id": "__AID__", "session_id": "dev-test-1", "user_message": "Hi, what do you have today?"}'"""

_NODE = """// Signature = "sha256=" + HMAC_SHA256(secret, `${X-Voxera-Timestamp}.` + rawBody). Use the RAW request bytes.
const crypto = require("crypto");
function verifyVoxera(secret, timestamp, rawBody, signature) {
  const expected = "sha256=" + crypto.createHmac("sha256", secret)
    .update(`${timestamp}.`).update(rawBody).digest("hex");
  const a = Buffer.from(expected), b = Buffer.from(signature || "");
  return a.length === b.length && crypto.timingSafeEqual(a, b);
}
// Express: app.post("/hook", express.raw({ type: "application/json" }), (req, res) =>
//   verifyVoxera(process.env.VOXERA_SECRET, req.get("X-Voxera-Timestamp"), req.body, req.get("X-Voxera-Signature"))
//     ? res.sendStatus(200) : res.sendStatus(401));"""

_PY = """# Signature = "sha256=" + HMAC_SHA256(secret, f"{X-Voxera-Timestamp}." + raw_body). Use the RAW request bytes.
import hashlib, hmac

def verify_voxera(secret: str, timestamp: str, raw_body: bytes, signature: str) -> bool:
    mac = hmac.new(secret.encode(), f"{timestamp}.".encode() + raw_body, hashlib.sha256)
    return hmac.compare_digest(f"sha256={mac.hexdigest()}", signature or "")
# FastAPI: body = await request.body(); verify_voxera(SECRET, request.headers["X-Voxera-Timestamp"], body,
#                                                     request.headers["X-Voxera-Signature"])"""


@router.get("/embed")
async def get_embed(agent_id: str, request: Request, db: AsyncSession = Depends(get_db),
                    user: User = Depends(get_current_user)) -> Dict[str, Any]:
    agent = await _owned_agent(db, agent_id, user)
    base = (os.environ.get("VOXERA_PUBLIC_API_URL") or str(request.base_url)).rstrip("/")
    fill = lambda s: (s.replace("__BASE__", base).replace("__AID__", agent.id)  # noqa: E731
                      .replace("__NAME__", html.escape(agent.name, quote=True)))
    return {
        "agent_id": agent.id, "agent_name": agent.name, "active_version": agent.active_version,
        "webhook_header": "X-Voxera-Signature",
        "widget_html": fill(_WIDGET), "curl_voice_turn": fill(_CURL),
        "verify_hmac_node": _NODE, "verify_hmac_python": _PY,
    }
