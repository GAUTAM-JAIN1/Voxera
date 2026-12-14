"""
Deepgram live-STT WebSocket proxy.

Browser (raw linear16 PCM, binary frames) -> FastAPI -> Deepgram `wss://api.deepgram.com/v1/listen`.
DEEPGRAM_API_KEY never leaves the server. Compact JSON events go back to the browser:
  {"type": "ready"}
  {"type": "interim", "text": "..."}
  {"type": "final", "text": "...", "speech_final": bool, "confidence": float}
  {"type": "utterance_end"}
  {"type": "speech_started"}
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import time
from typing import Any, Dict, List, Optional
from urllib.parse import urlencode

import websockets
from fastapi import WebSocket

from backend.config import settings

logger = logging.getLogger("voxera.deepgram_stream")

DEEPGRAM_WS_URL = "wss://api.deepgram.com/v1/listen"
CLOSE_NOT_CONFIGURED = 4403
CLOSE_ORIGIN = 4401
CLOSE_BUSY = 4429
CLOSE_UPSTREAM = 4502
MAX_CONCURRENT_STREAMS = int(os.getenv("DEEPGRAM_MAX_STREAMS", "8"))
MAX_SESSION_SECONDS = int(os.getenv("DEEPGRAM_MAX_SESSION_S", "900"))

_active = 0


def build_deepgram_url(
    model: Optional[str] = None,
    language: Optional[str] = None,
    sample_rate: int = 16000,
    keywords: Optional[List[str]] = None,
    budget_mode: bool = False,
) -> str:
    m = model or ("nova-2" if budget_mode else os.getenv("DEEPGRAM_MODEL", "nova-3"))
    lang = language or os.getenv("DEEPGRAM_LANGUAGE", "multi")
    params: List[tuple[str, str]] = [
        ("model", m),
        ("language", lang),
        ("encoding", "linear16"),
        ("sample_rate", str(sample_rate)),
        ("channels", "1"),
        ("interim_results", "true"),
        ("smart_format", "true"),
        ("endpointing", "550"),
        ("utterance_end_ms", "1200"),
        ("vad_events", "true"),
    ]
    if keywords:
        key_name = "keyterm" if "nova-3" in m else "keywords"
        for kw in keywords:
            clean = kw.strip() if isinstance(kw, str) else ""
            if clean:
                params.append((key_name, clean))
    return f"{DEEPGRAM_WS_URL}?{urlencode(params)}"


async def get_agent_keywords(agent_id: str) -> List[str]:
    """Fetch active agent catalog item names and aliases for Deepgram keyword/keyterm boosting."""
    if not agent_id:
        return []
    try:
        from backend.services.catalog_cache import _CACHE, _is_fresh, get_agent_snapshot
        snap = _CACHE.get(agent_id)
        if not snap or not _is_fresh(snap):
            from backend.database import async_session_factory
            async with async_session_factory() as db:
                snap = await get_agent_snapshot(db, agent_id)
        terms: List[str] = []
        if snap and snap.items:
            for item in snap.items:
                if item.name:
                    terms.append(item.name.strip())
                for alias in (item.aliases or []):
                    if alias:
                        terms.append(alias.strip())
        # Also include top RAG chunk titles (policies/FAQs/docs) for domain boosting
        from backend.services.knowledge_rag import _RAG_CACHE
        rag_entry = _RAG_CACHE.get(agent_id)
        if rag_entry:
            for ch in rag_entry[0][:25]:
                if ch.title and not ch.title.startswith("Policy:"):
                    terms.append(ch.title.strip())
        seen = set()
        deduped = []
        for t in terms:
            clean = t.strip()
            if clean and clean.lower() not in seen:
                seen.add(clean.lower())
                deduped.append(clean)
        return deduped[:50]
    except Exception as exc:  # noqa: BLE001
        logger.warning("Could not load catalog keywords for agent %s: %s: %s", agent_id, type(exc).__name__, exc)
        return []


def parse_deepgram_message(raw: Any) -> Optional[Dict[str, Any]]:
    """Deepgram JSON -> compact browser event (or None to drop)."""
    try:
        msg = json.loads(raw)
    except (TypeError, ValueError):
        return None
    if not isinstance(msg, dict):
        return None
    kind = msg.get("type")
    if kind == "Results":
        alts = (msg.get("channel") or {}).get("alternatives") or [{}]
        alt = alts[0] if alts else {}
        text = str(alt.get("transcript") or "").strip()
        if msg.get("is_final"):
            speech_final = bool(msg.get("speech_final"))
            if not text and not speech_final:
                return None
            return {"type": "final", "text": text, "speech_final": speech_final,
                    "confidence": float(alt.get("confidence") or 0.0)}
        if not text:
            return None
        return {"type": "interim", "text": text}
    if kind == "UtteranceEnd":
        return {"type": "utterance_end"}
    if kind == "SpeechStarted":
        return {"type": "speech_started"}
    return None


def parse_control_message(raw: str) -> Optional[str]:
    """Browser text frame -> allowed Deepgram control type, else None."""
    try:
        msg = json.loads(raw)
    except (TypeError, ValueError):
        return None
    t = msg.get("type") if isinstance(msg, dict) else None
    return t if t in ("KeepAlive", "Finalize") else None


def _origin_allowed(ws: WebSocket) -> bool:
    origin = ws.headers.get("origin")
    allowed = settings.cors_origins
    if settings.DEBUG or "*" in allowed or not origin:
        return True
    return origin in allowed or origin.rstrip("/") in allowed


async def _connect_upstream(url: str, headers: Dict[str, str]):
    try:  # websockets >= 14
        return await websockets.connect(url, additional_headers=headers, open_timeout=5)
    except TypeError:  # websockets < 14
        return await websockets.connect(url, extra_headers=headers, open_timeout=5)


async def _browser_to_dg(ws: WebSocket, dg: Any) -> None:
    while True:
        msg = await ws.receive()
        if msg["type"] == "websocket.disconnect":
            break
        if msg.get("bytes") is not None:
            await dg.send(msg["bytes"])
        elif msg.get("text") is not None:
            ctrl = parse_control_message(msg["text"])
            if ctrl:
                await dg.send(json.dumps({"type": ctrl}))
    with contextlib.suppress(Exception):
        await dg.send(json.dumps({"type": "CloseStream"}))


async def _dg_to_browser(ws: WebSocket, dg: Any, t0: float) -> None:
    async for raw in dg:
        if isinstance(raw, (bytes, bytearray)):
            continue
        out = parse_deepgram_message(raw)
        if out is None:
            continue
        if out["type"] == "final" and out["text"]:
            logger.info("dg final: %d chars, speech_final=%s (+%dms)", len(out["text"]),
                        out["speech_final"], int((time.monotonic() - t0) * 1000))
        await ws.send_json(out)


async def proxy_stt_socket(ws: WebSocket) -> None:
    global _active
    await ws.accept()
    if not settings.DEEPGRAM_API_KEY:
        await ws.close(code=CLOSE_NOT_CONFIGURED, reason="DEEPGRAM_NOT_CONFIGURED")
        return
    if not _origin_allowed(ws):
        await ws.close(code=CLOSE_ORIGIN, reason="ORIGIN_NOT_ALLOWED")
        return
    if _active >= MAX_CONCURRENT_STREAMS:
        await ws.close(code=CLOSE_BUSY, reason="STT_BUSY")
        return

    _active += 1
    t0 = time.monotonic()
    dg = None
    tasks: list = []
    try:
        sample_rate_raw = ws.query_params.get("sample_rate", "16000")
        try:
            sample_rate = int(sample_rate_raw)
        except ValueError:
            sample_rate = 16000

        agent_id = ws.query_params.get("agent_id") or ""
        keywords = await get_agent_keywords(agent_id) if agent_id else []

        primary_model = os.getenv("DEEPGRAM_MODEL", "nova-3")
        primary_lang = os.getenv("DEEPGRAM_LANGUAGE", "multi")
        primary_url = build_deepgram_url(
            model=primary_model,
            language=primary_lang,
            sample_rate=sample_rate,
            keywords=keywords,
        )
        headers = {"Authorization": f"Token {settings.DEEPGRAM_API_KEY}"}

        try:
            dg = await _connect_upstream(primary_url, headers)
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "Deepgram primary connect failed (%s, %s): %s. Trying nova-2 fallback...",
                primary_model, primary_lang, type(exc).__name__,
            )
            fallback_url = build_deepgram_url(
                model="nova-2",
                language="hi",
                sample_rate=sample_rate,
                keywords=keywords,
            )
            try:
                dg = await _connect_upstream(fallback_url, headers)
            except Exception as exc2:  # noqa: BLE001
                logger.warning("Deepgram fallback connect also failed: %s", type(exc2).__name__)
                await ws.close(code=CLOSE_UPSTREAM, reason="DEEPGRAM_UPSTREAM_FAILED")
                return

        logger.info("dg stream open (+%dms, active=%d, rate=%d, terms=%d)",
                    int((time.monotonic() - t0) * 1000), _active, sample_rate, len(keywords))
        await ws.send_json({"type": "ready"})

        tasks = [asyncio.create_task(_browser_to_dg(ws, dg)), asyncio.create_task(_dg_to_browser(ws, dg, t0))]
        done, _ = await asyncio.wait(tasks, timeout=MAX_SESSION_SECONDS, return_when=asyncio.FIRST_COMPLETED)
        for d in done:
            exc = d.exception()
            if exc and not isinstance(exc, (websockets.ConnectionClosed, asyncio.CancelledError)):
                logger.warning("dg proxy task error: %s", type(exc).__name__)
    except Exception as exc:  # noqa: BLE001
        logger.warning("dg proxy error: %s", type(exc).__name__)
    finally:
        _active = max(0, _active - 1)
        for t in tasks:
            t.cancel()
        for t in tasks:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await t
        if dg is not None:
            with contextlib.suppress(Exception):
                await dg.close()
        with contextlib.suppress(Exception):
            await ws.close()
        logger.info("dg stream closed (%ds)", int(time.monotonic() - t0))
