"""
Per-session conversation memory.

- recent_turns   : last 8 messages, verbatim {role, content}
- rolling_summary: compressed older turns, updated in the background (asyncio.create_task)
- Storage        : redis.asyncio when REDIS_URL is set, otherwise a TTL'd in-process dict
- TTL            : 30 minutes of inactivity (sliding)
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import Any, Awaitable, Callable, Dict, List, Optional, Set, Tuple

from backend.config import settings
from backend.services import llm_router

logger = logging.getLogger("voxera.context_memory")

Turn = Dict[str, str]
Summarizer = Callable[[str, List[Turn]], Awaitable[str]]

DEFAULT_TTL_SECONDS = 30 * 60
MAX_RECENT_TURNS = 8
MAX_SUMMARY_CHARS = 1800
MAX_TURN_CHARS = 2000
VALID_ROLES = {"user", "assistant", "system"}
KEY_PREFIX = "voxera:ctx:"

SUMMARY_SYSTEM_PROMPT = (
    "You compress a conversation into a running factual summary for a voice agent. "
    "Merge the EXISTING SUMMARY with the NEW TURNS. Keep: caller name/contact details, currently active ordered "
    "items and quantities, prices quoted, decisions, and constraints. "
    "CRITICAL: If the customer modifies, replaces, or cancels an item (e.g. 'X ki jagah Y'), update the order to reflect "
    "the new item and remove the replaced/cancelled item from the summary. Drop greetings and filler. Max 120 words. Output ONLY the summary text."
)


# ----------------------------------------------------------------------------
# Storage backends
# ----------------------------------------------------------------------------


class _MemoryBackend:
    def __init__(self, max_sessions: int = 2000) -> None:
        self._data: Dict[str, Dict[str, Any]] = {}
        self._max_sessions = max_sessions

    def _purge(self, now: float) -> None:
        expired = [k for k, v in self._data.items() if v["expires"] <= now]
        for k in expired:
            del self._data[k]
        if len(self._data) > self._max_sessions:
            oldest = sorted(self._data.items(), key=lambda kv: kv[1]["expires"])
            for k, _ in oldest[: max(1, len(self._data) // 10)]:
                del self._data[k]

    async def append_turn(self, sid: str, turn: Turn, max_recent: int, ttl: int) -> List[Turn]:
        now = time.time()
        self._purge(now)
        entry = self._data.setdefault(sid, {"turns": [], "summary": "", "expires": now + ttl})
        entry["turns"].append(turn)
        overflow: List[Turn] = []
        if len(entry["turns"]) > max_recent:
            overflow = entry["turns"][:-max_recent]
            entry["turns"] = entry["turns"][-max_recent:]
        entry["expires"] = now + ttl
        return overflow

    async def read(self, sid: str, ttl: int) -> Tuple[List[Turn], str]:
        now = time.time()
        entry = self._data.get(sid)
        if entry is None or entry["expires"] <= now:
            self._data.pop(sid, None)
            return [], ""
        entry["expires"] = now + ttl
        return list(entry["turns"]), entry["summary"]

    async def write_summary(self, sid: str, summary: str, ttl: int) -> None:
        now = time.time()
        entry = self._data.setdefault(sid, {"turns": [], "summary": "", "expires": now + ttl})
        entry["summary"] = summary
        entry["expires"] = now + ttl

    async def clear(self, sid: str) -> None:
        self._data.pop(sid, None)

    async def close(self) -> None:
        self._data.clear()


class _RedisBackend:
    def __init__(self, redis_url: str) -> None:
        import redis.asyncio as aioredis

        self._r = aioredis.from_url(
            redis_url,
            decode_responses=True,
            socket_timeout=1.5,
            socket_connect_timeout=1.5,
            health_check_interval=0,
        )

    @staticmethod
    def _keys(sid: str) -> Tuple[str, str]:
        return f"{KEY_PREFIX}{sid}:turns", f"{KEY_PREFIX}{sid}:summary"

    async def append_turn(self, sid: str, turn: Turn, max_recent: int, ttl: int) -> List[Turn]:
        tk, sk = self._keys(sid)
        async with self._r.pipeline(transaction=True) as pipe:
            pipe.rpush(tk, json.dumps(turn, ensure_ascii=False))
            pipe.lrange(tk, 0, -(max_recent + 1))  # everything older than the last `max_recent`
            pipe.ltrim(tk, -max_recent, -1)
            pipe.expire(tk, ttl)
            pipe.expire(sk, ttl)
            results = await pipe.execute()
        return [json.loads(x) for x in results[1]]

    async def read(self, sid: str, ttl: int) -> Tuple[List[Turn], str]:
        tk, sk = self._keys(sid)
        async with self._r.pipeline(transaction=False) as pipe:
            pipe.lrange(tk, 0, -1)
            pipe.get(sk)
            pipe.expire(tk, ttl)
            pipe.expire(sk, ttl)
            raw_turns, summary, _, _ = await pipe.execute()
        return [json.loads(x) for x in raw_turns], summary or ""

    async def write_summary(self, sid: str, summary: str, ttl: int) -> None:
        tk, sk = self._keys(sid)
        async with self._r.pipeline(transaction=False) as pipe:
            pipe.set(sk, summary, ex=ttl)
            pipe.expire(tk, ttl)
            await pipe.execute()

    async def clear(self, sid: str) -> None:
        await self._r.delete(*self._keys(sid))

    async def close(self) -> None:
        try:
            await self._r.aclose()
        except Exception:  # noqa: BLE001
            pass


# ----------------------------------------------------------------------------
# Manager
# ----------------------------------------------------------------------------


async def _default_summarizer(existing_summary: str, overflow: List[Turn]) -> str:
    transcript = "\n".join(f"{t['role']}: {t['content']}" for t in overflow)
    user_msg = f"EXISTING SUMMARY:\n{existing_summary or '(none)'}\n\nNEW TURNS:\n{transcript}"
    return await llm_router.chat_text(
        llm_router.SUMMARIZER,
        [{"role": "system", "content": SUMMARY_SYSTEM_PROMPT}, {"role": "user", "content": user_msg}],
        temperature=0.1,
        max_tokens=300,
    )


def _heuristic_summary(existing_summary: str, overflow: List[Turn]) -> str:
    """No-LLM fallback so older context is never silently lost."""
    lines = [f"{t['role'][0].upper()}: {t['content'][:140]}" for t in overflow]
    merged = (existing_summary + "\n" if existing_summary else "") + " | ".join(lines)
    return merged[-MAX_SUMMARY_CHARS:]


class ContextWindowManager:
    def __init__(
        self,
        redis_url: str = "",
        ttl_seconds: int = DEFAULT_TTL_SECONDS,
        max_recent_turns: int = MAX_RECENT_TURNS,
        summarizer: Optional[Summarizer] = None,
    ) -> None:
        self.ttl = ttl_seconds
        self.max_recent = max_recent_turns
        self._summarizer: Summarizer = summarizer or _default_summarizer
        self._memory = _MemoryBackend()
        self._redis: Optional[_RedisBackend] = None
        if (redis_url or "").strip():
            try:
                self._redis = _RedisBackend(redis_url.strip())
                logger.info("ContextWindowManager using Redis backend.")
            except Exception as exc:  # noqa: BLE001
                logger.error("Redis init failed (%s); using in-memory context store.", exc)
        else:
            logger.info("REDIS_URL empty; ContextWindowManager using in-memory store.")

        self._locks: Dict[str, asyncio.Lock] = {}
        self._pending: Dict[str, int] = {}
        self._tasks: Set[asyncio.Task] = set()

    @property
    def backend_name(self) -> str:
        return "redis" if self._redis else "memory"

    async def _call(self, method: str, *args: Any) -> Any:
        if method == "read":
            sid = args[0]
            # RAM-first mirror (0ms on active sessions); cold miss checks Redis with a hard 1.5s cap.
            if sid in self._memory._data:
                return await self._memory.read(*args)
            if self._redis is not None:
                try:
                    turns, summary = await asyncio.wait_for(self._redis.read(*args), timeout=1.5)
                    self._memory._data[sid] = {
                        "turns": list(turns),
                        "summary": summary,
                        "expires": time.time() + self.ttl,
                    }
                    return turns, summary
                except Exception as exc:  # noqa: BLE001
                    logger.warning("Redis read failed/timed out (%s); using memory.", type(exc).__name__)
            return await self._memory.read(*args)

        # Write operations: update RAM mirror immediately (0ms), then mirror to Redis (1.5s cap, fail-open).
        mem_res = await getattr(self._memory, method)(*args)
        if self._redis is not None:
            try:
                redis_res = await asyncio.wait_for(getattr(self._redis, method)(*args), timeout=1.5)
                if method == "append_turn" and mem_res:
                    return mem_res
                return redis_res if method != "append_turn" else mem_res
            except Exception as exc:  # noqa: BLE001
                logger.warning("Redis %s failed/timed out (%s); RAM mirror keeps session alive.", method, type(exc).__name__)
        return mem_res

    # ---- public API ----

    async def add_turn(self, session_id: str, role: str, content: str) -> None:
        if role not in VALID_ROLES:
            raise ValueError(f"Invalid role {role!r}; expected one of {sorted(VALID_ROLES)}")
        text = (content or "").strip()
        if not text:
            return
        turn: Turn = {"role": role, "content": text[:MAX_TURN_CHARS]}
        overflow: List[Turn] = await self._call("append_turn", session_id, turn, self.max_recent, self.ttl)
        if overflow:
            self._schedule_summary(session_id, overflow)

    async def get_context(self, session_id: str) -> Dict[str, Any]:
        turns, summary = await self._call("read", session_id, self.ttl)
        return {"recent_turns": turns, "rolling_summary": summary}

    async def build_messages(self, session_id: str, system_prompt: str) -> List[Turn]:
        """[system(+summary)] + last 8 verbatim turns, ready for llm_router."""
        ctx = await self.get_context(session_id)
        system = system_prompt
        if ctx["rolling_summary"]:
            system = f"{system_prompt}\n\nSUMMARY OF EARLIER CONVERSATION:\n{ctx['rolling_summary']}"
        return [{"role": "system", "content": system}] + ctx["recent_turns"]

    async def clear(self, session_id: str) -> None:
        await self._call("clear", session_id)

    async def wait_for_summaries(self) -> None:
        """Await in-flight background summaries (useful for tests / graceful shutdown)."""
        if self._tasks:
            await asyncio.gather(*list(self._tasks), return_exceptions=True)

    async def close(self) -> None:
        await self.wait_for_summaries()
        if self._redis is not None:
            await self._redis.close()
        await self._memory.close()

    # ---- background summarization ----

    def _schedule_summary(self, session_id: str, overflow: List[Turn]) -> None:
        self._pending[session_id] = self._pending.get(session_id, 0) + 1
        task = asyncio.create_task(self._summarize(session_id, overflow))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _summarize(self, session_id: str, overflow: List[Turn]) -> None:
        lock = self._locks.setdefault(session_id, asyncio.Lock())  # FIFO -> summaries apply in order
        try:
            async with lock:
                _, current = await self._call("read", session_id, self.ttl)
                try:
                    new_summary = await asyncio.wait_for(self._summarizer(current, overflow), timeout=25.0)
                    new_summary = (new_summary or "").strip()
                    if not new_summary:
                        raise ValueError("empty summary")
                except Exception as exc:  # noqa: BLE001
                    logger.warning("Summarizer failed (%s); using heuristic summary.", type(exc).__name__)
                    new_summary = _heuristic_summary(current, overflow)
                await self._call("write_summary", session_id, new_summary[:MAX_SUMMARY_CHARS], self.ttl)
        except Exception:  # noqa: BLE001
            logger.exception("Background summary task crashed for session %s", session_id)
        finally:
            remaining = self._pending.get(session_id, 1) - 1
            if remaining <= 0:
                self._pending.pop(session_id, None)
                self._locks.pop(session_id, None)
            else:
                self._pending[session_id] = remaining


_manager: Optional[ContextWindowManager] = None


def get_context_manager() -> ContextWindowManager:
    """Process-wide singleton configured from settings.REDIS_URL."""
    global _manager
    if _manager is None:
        _manager = ContextWindowManager(redis_url=settings.REDIS_URL)
    return _manager
