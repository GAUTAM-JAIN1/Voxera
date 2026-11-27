"""
Deepgram live-STT WebSocket proxy.

Browser (16kHz linear16 PCM, binary frames) -> FastAPI -> Deepgram `wss://api.deepgram.com/v1/listen`.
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
from typing import Any, Dict, Optional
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


def build_deepgram_url(model: Optional[str] = None, language: Optional[str] = None) -> str:
    params = {
        "model": model or os.getenv("DEEPGRAM_MODEL", "nova-2"),
        "language": language or os.getenv("DEEPGRAM_LANGUAGE", "multi"),
        "encoding": "linear16",
        "sample_rate": "16000",
        "channels": "1",
        "interim_results": "true",
        "smart_format": "true",
        "endpointing": "350",
        "utterance_end_ms": "1000",
        "vad_events": "true",
    }
    return f"{DEEPGRAM_WS_URL}?{urlencode(params)}"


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
        try:
            dg = await _connect_upstream(
                build_deepgram_url(), {"Authorization": f"Token {settings.DEEPGRAM_API_KEY}"})
        except Exception as exc:  # noqa: BLE001  (message could echo headers: log type only)
            logger.warning("Deepgram upstream connect failed: %s", type(exc).__name__)
            await ws.close(code=CLOSE_UPSTREAM, reason="DEEPGRAM_UPSTREAM_FAILED")
            return
        logger.info("dg stream open (+%dms, active=%d)", int((time.monotonic() - t0) * 1000), _active)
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
