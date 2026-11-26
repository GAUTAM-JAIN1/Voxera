"""
Phase 3C: bounded in-process SSE bus for the Owner Ops Dashboard.

Single-worker (`--workers 1`) 512MB deployment: all state is one module-level dict. Each
browser tab gets a bounded asyncio.Queue; a slow tab sheds its OLDEST frame instead of
blocking the publisher or growing memory. Pure deterministic async Python -- 0 LLM calls.

Does not modify main.py, models.py, database.py, outbox_dispatcher.py, telegram_bot.py,
catalog_cache.py, voice_io.py, or frontend/.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
from typing import Any, AsyncIterator, Dict, Set

from backend.services import outbox_dispatcher as od

logger = logging.getLogger("voxera.ops_sse")

MAX_SUBSCRIBERS_PER_AGENT = 20
QUEUE_MAXSIZE = 50

_subscribers: Dict[str, Set[asyncio.Queue]] = {}


class SubscriberLimitReached(RuntimeError):
    """An agent already has MAX_SUBSCRIBERS_PER_AGENT live dashboards open."""


def format_sse(event_type: str, data: Dict[str, Any]) -> str:
    """One SSE frame: event line, single-line JSON data line, blank line terminator."""
    body = json.dumps(data, default=str, ensure_ascii=False, separators=(",", ":"))
    return f"event: {event_type}\ndata: {body}\n\n"


def subscriber_count(agent_id: str) -> int:
    return len(_subscribers.get(agent_id, ()))


@contextlib.asynccontextmanager
async def subscribe(agent_id: str) -> AsyncIterator[asyncio.Queue]:
    """Yields this client's bounded frame queue and always unregisters it on exit."""
    queues = _subscribers.setdefault(agent_id, set())
    if len(queues) >= MAX_SUBSCRIBERS_PER_AGENT:
        raise SubscriberLimitReached(agent_id)
    queue: asyncio.Queue = asyncio.Queue(maxsize=QUEUE_MAXSIZE)
    queues.add(queue)
    try:
        yield queue
    finally:
        queues.discard(queue)
        if not queues:
            _subscribers.pop(agent_id, None)


def _offer(queue: asyncio.Queue, frame: str) -> bool:
    """Non-blocking put. On a full queue, drop the oldest frame so the newest always lands."""
    try:
        queue.put_nowait(frame)
        return True
    except asyncio.QueueFull:
        pass
    with contextlib.suppress(asyncio.QueueEmpty):
        queue.get_nowait()
    try:
        queue.put_nowait(frame)
        return True
    except asyncio.QueueFull:
        return False


def publish(agent_id: str, event_type: str, data: Dict[str, Any]) -> int:
    """Fans one frame out to every live subscriber of `agent_id`. Never raises.

    Returns how many subscribers were notified."""
    try:
        frame = format_sse(event_type, data)
        notified = 0
        for queue in list(_subscribers.get(agent_id, ())):
            if _offer(queue, frame):
                notified += 1
        return notified
    except Exception:  # noqa: BLE001 -- a committed write must never fail because of live UI
        logger.exception("ops_sse publish failed for agent %s", agent_id)
        return 0


def _owner_dashboard_listener(payload: Dict[str, Any]) -> None:
    """Bridges Task 3A owner_dashboard deliveries into live SSE frames.

    The dispatcher hands this listener the payload dict only. Routing is strictly by
    payload['agent_id']; a payload without one is dropped, never broadcast, so one
    tenant's order can never appear on another tenant's dashboard."""
    data = dict(payload or {})
    agent_id = data.get("agent_id")
    if not agent_id:
        logger.debug("owner_dashboard payload has no agent_id; SSE bridge skipped")
        return
    publish(str(agent_id), str(data.get("event") or "notification"), data)


def register_ops_sse_listener() -> None:
    """Idempotent. Call once from main.py, before await start_outbox_worker()."""
    if _owner_dashboard_listener not in od._OWNER_DASHBOARD_LISTENERS:
        od.register_owner_dashboard_listener(_owner_dashboard_listener)
