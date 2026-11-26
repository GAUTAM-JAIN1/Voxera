"""
Voice I/O Service:
- STT: Primary Groq Whisper (whisper-large-v3-turbo, Hinglish-tuned) + Deepgram (nova-3/nova-2) fallback.
- TTS: Primary Edge-TTS (en-IN-NeerjaNeural, natural Indian accent) + ElevenLabs flash v2.5 + Deepgram Aura fallback.
Render 512MB RAM safe, zero heavy native SDKs, ultra-low latency.
"""
from __future__ import annotations

import asyncio
import io
import logging
import re
import time
from typing import Optional, Tuple

import edge_tts
import httpx

from backend.config import settings

logger = logging.getLogger("voxera.voice_io")

# Tested & verified working natural female voices
DEFAULT_EDGE_TTS_VOICE = "en-IN-NeerjaNeural"         # Crisp, natural Indian Hinglish voice
DEFAULT_ELEVENLABS_VOICE_ID = "EXAVITQu4vr4xnSDxMaL"  # Sarah - Confident female
DEFAULT_ELEVENLABS_MODEL_ID = "eleven_flash_v2_5"      # Multilingual v2.5
DEFAULT_DEEPGRAM_TTS_MODEL = "aura-asteria-en"         # Conversational female

# Cooldown circuit breaker: skips ElevenLabs on quota/auth failure for 30 minutes
_elevenlabs_cooldown_until: float = 0.0
ELEVENLABS_COOLDOWN_SECONDS: float = 1800.0  # 30 minutes cooldown

# Persistent connection-pooled client: eliminates 300-400ms TLS handshake latency on every turn
_shared_client: Optional[httpx.AsyncClient] = None

# Known Whisper silence hallucinations on short/empty audio
WHISPER_HALLUCINATIONS = {
    "thank you", "thank you.", "thank you very much", "thank you very much.",
    "thanks for watching", "thanks for watching.", "thanks for listening", "thanks for listening.",
    "you", "you.", "bye", "bye.", "subtitles by", "subscribe", "like and subscribe",
    "so", "the", ".", "!", "?", "...", "hmm", "uh", "um",
}


def _get_client() -> httpx.AsyncClient:
    global _shared_client
    if _shared_client is None or _shared_client.is_closed:
        _shared_client = httpx.AsyncClient(
            timeout=15.0,
            limits=httpx.Limits(max_keepalive_connections=20, max_connections=50, keepalive_expiry=30.0),
        )
    return _shared_client


def _ext_for(content_type: str) -> str:
    ct = (content_type or "").lower()
    if "wav" in ct:
        return "wav"
    if "mp4" in ct or "aac" in ct or "m4a" in ct:
        return "mp4"
    if "ogg" in ct:
        return "ogg"
    return "webm"


class VoiceServiceError(RuntimeError):
    """Raised when STT or TTS external provider fails."""


# ----------------------------------------------------------------------------
# Text Sanitization for Natural Speech
# ----------------------------------------------------------------------------

def sanitize_for_tts(text: str) -> str:
    """
    Cleans markdown formatting, currency symbols, and abbreviations
    so TTS models speak naturally without reading symbols or markdown.
    """
    if not text:
        return ""
    # 1. Currency to spoken words: ₹360 -> 360 rupees, Rs. 200 -> 200 rupees
    t = re.sub(r"[₹]\s*(\d(?:[\d,]*\d)?)", lambda m: m.group(1).replace(",", "") + " rupees", text)
    t = re.sub(r"\b(?:Rs\.?|rs\.?|INR)\s*(\d(?:[\d,]*\d)?)", lambda m: m.group(1).replace(",", "") + " rupees", t)
    t = t.replace("₹", " rupees ")
    t = re.sub(r"(?<=\d),(?=\d{3}\b)", "", t)  # 1,200 -> 1200 so TTS says "twelve hundred"

    # 2. Symbols to spoken words
    t = t.replace("&", " and ")
    t = t.replace("@", " at ")
    t = t.replace("%", " percent ")

    # 3. Strip markdown syntax: bold, italics, headers, lists, blockquotes
    t = re.sub(r"\*\*(.*?)\*\*", r"\1", t)
    t = re.sub(r"\*(.*?)\*", r"\1", t)
    t = re.sub(r"__(.*?)__", r"\1", t)
    t = re.sub(r"_(.*?)_", r"\1", t)
    t = re.sub(r"#{1,6}\s*", "", t)
    t = re.sub(r"^\s*[-*•]\s+", "", t, flags=re.MULTILINE)
    t = re.sub(r"^\s*>\s+", "", t, flags=re.MULTILINE)
    t = re.sub(r"`.*?`", "", t)

    # 4. Strip emojis and unpronounceable characters
    t = re.sub(r"[^\w\s.,!?'\-\u0900-\u097F]", " ", t)

    # 5. Collapse excessive whitespace
    t = re.sub(r"\s+", " ", t).strip()
    return t


# ----------------------------------------------------------------------------
# STT Transcription (Groq Whisper Primary + Deepgram Fallback)
# ----------------------------------------------------------------------------

async def transcribe_audio_groq_whisper(
    file_bytes: bytes,
    content_type: str = "audio/webm",
) -> Tuple[str, float, int]:
    """Transcribes audio using Groq Whisper large-v3-turbo with Hinglish priming."""
    if not settings.GROQ_API_KEY:
        raise VoiceServiceError("GROQ_API_KEY is not configured")

    url = "https://api.groq.com/openai/v1/audio/transcriptions"
    headers = {"Authorization": f"Bearer {settings.GROQ_API_KEY}"}
    client = _get_client()

    # Determine extension
    ext = _ext_for(content_type)
    files = {"file": (f"audio.{ext}", file_bytes, content_type)}
    data = {
        "model": "whisper-large-v3-turbo",
        "temperature": "0",
        "response_format": "verbose_json",
        "prompt": "Indian Hinglish customer conversation in Roman script: bhaiya menu mein kya hai, price kitna hai, booking, service, order, table, rate.",
    }

    t0 = time.monotonic()
    resp = await client.post(url, headers=headers, files=files, data=data)
    latency_ms = int((time.monotonic() - t0) * 1000)

    if resp.status_code != 200:
        raise VoiceServiceError(f"Groq Whisper returned {resp.status_code}: {resp.text[:100]}")

    payload = resp.json()
    transcript = str(payload.get("text", "")).strip()

    # Silence & Hallucination Filter
    clean_lower = transcript.lower().strip().rstrip(".!?,")
    if not clean_lower or clean_lower in WHISPER_HALLUCINATIONS or len(clean_lower) < 2:
        return "", 0.0, latency_ms

    segments = payload.get("segments", [])
    if segments:
        avg_no_speech = sum(s.get("no_speech_prob", 0.0) for s in segments) / len(segments)
        avg_logprob = sum(s.get("avg_logprob", 0.0) for s in segments) / len(segments)
        # Whisper's own silence rule: high no_speech_prob AND low confidence. no_speech_prob alone
        # wrongly drops quiet / accented Hinglish speech.
        if avg_no_speech > 0.6 and avg_logprob < -1.0:
            logger.info("Filtered Whisper silence (no_speech=%.2f logprob=%.2f): %r", avg_no_speech, avg_logprob, transcript)
            return "", 0.0, latency_ms

    confidence = 0.95
    logger.info("Groq Whisper ok: %r (%dms)", transcript, latency_ms)
    return transcript, confidence, latency_ms


async def transcribe_audio_deepgram(
    file_bytes: bytes,
    content_type: str = "audio/webm",
) -> Tuple[str, float, int]:
    """Fallback STT using Deepgram nova-3 multilingual or nova-2."""
    if not settings.DEEPGRAM_API_KEY:
        raise VoiceServiceError("DEEPGRAM_API_KEY is not configured")

    # Try nova-3 with multilingual support first
    url = "https://api.deepgram.com/v1/listen?model=nova-3&language=multi&smart_format=true"
    headers = {
        "Authorization": f"Token {settings.DEEPGRAM_API_KEY}",
        "Content-Type": content_type or "audio/webm",
    }

    t0 = time.monotonic()
    client = _get_client()
    try:
        resp = await client.post(url, headers=headers, content=file_bytes)
        if resp.status_code != 200:
            # Fallback to nova-2 with detect_language
            url_fallback = "https://api.deepgram.com/v1/listen?model=nova-2&detect_language=true&smart_format=true"
            resp = await client.post(url_fallback, headers=headers, content=file_bytes)
    except Exception as exc:
        raise VoiceServiceError(f"Deepgram request error: {exc}") from exc

    latency_ms = int((time.monotonic() - t0) * 1000)
    if resp.status_code != 200:
        raise VoiceServiceError(f"Deepgram returned {resp.status_code}: {resp.text[:100]}")

    data = resp.json()
    channels = data.get("results", {}).get("channels", [])
    if not channels:
        return "", 0.0, latency_ms
    alt = channels[0].get("alternatives", [{}])[0]
    transcript = str(alt.get("transcript", "")).strip()
    confidence = float(alt.get("confidence", 0.0))

    if len(transcript) < 2 or confidence < 0.2:
        return "", confidence, latency_ms

    logger.info("Deepgram stt ok: %r (conf: %.2f, %dms)", transcript, confidence, latency_ms)
    return transcript, confidence, latency_ms


async def transcribe_audio(
    file_bytes: bytes,
    content_type: str = "audio/webm",
) -> Tuple[str, float, int]:
    """
    Primary STT router:
    Tries Groq Whisper first (<800ms, primed for Indian Hinglish).
    Falls back to Deepgram if Groq fails or unconfigured.
    """
    if not file_bytes or len(file_bytes) < 800:
        return "", 0.0, 0
    content_type = (content_type or "audio/webm").split(";")[0].strip() or "audio/webm"

    # 1. Groq Whisper Large v3 Turbo
    if settings.GROQ_API_KEY:
        try:
            return await transcribe_audio_groq_whisper(file_bytes, content_type)
        except Exception as exc:
            logger.warning("Groq Whisper failed (%s). Failing over to Deepgram...", exc)

    # 2. Deepgram Fallback
    if settings.DEEPGRAM_API_KEY:
        return await transcribe_audio_deepgram(file_bytes, content_type)

    raise VoiceServiceError("No STT provider configured (set GROQ_API_KEY or DEEPGRAM_API_KEY).")


# ----------------------------------------------------------------------------
# TTS Synthesis (Edge-TTS Primary -> ElevenLabs -> Deepgram Aura)
# ----------------------------------------------------------------------------

async def synthesize_speech_edge_tts(
    clean_text: str,
    voice: str = DEFAULT_EDGE_TTS_VOICE,
    rate: Optional[str] = None,
    timeout: float = 6.0,
) -> Tuple[bytes, int]:
    """
    Synthesize speech using Microsoft Edge TTS (en-IN-NeerjaNeural, en-IN-PrabhatNeural, etc.).
    Natural Indian accent, zero quota issues, in-memory audio/mpeg bytes.
    Strict timeout protects against cloud network lag.
    """
    t0 = time.monotonic()

    async def _run() -> bytes:
        r = rate or "+0%"
        comm = edge_tts.Communicate(clean_text, voice, rate=r)
        buf = io.BytesIO()
        async for chunk in comm.stream():
            if chunk["type"] == "audio":
                buf.write(chunk["data"])
        return buf.getvalue()

    try:
        audio_bytes = await asyncio.wait_for(_run(), timeout=timeout)
        if len(audio_bytes) < 100:
            raise VoiceServiceError("Edge-TTS returned empty audio")
        latency_ms = int((time.monotonic() - t0) * 1000)
        logger.info("Edge-TTS ok: %d bytes (%dms, voice: %s, rate: %s)", len(audio_bytes), latency_ms, voice, rate or "+0%")
        return audio_bytes, latency_ms
    except Exception as exc:
        logger.warning("Edge-TTS error (%s): %s", voice, exc)
        if voice != DEFAULT_EDGE_TTS_VOICE:
            try:
                comm_fb = edge_tts.Communicate(clean_text, DEFAULT_EDGE_TTS_VOICE, rate=rate or "+0%")
                buf_fb = io.BytesIO()
                async for chunk in comm_fb.stream():
                    if chunk["type"] == "audio":
                        buf_fb.write(chunk["data"])
                fb_bytes = buf_fb.getvalue()
                if len(fb_bytes) >= 100:
                    lat_fb = int((time.monotonic() - t0) * 1000)
                    logger.info("Edge-TTS fallback ok: %d bytes (%dms, voice: %s)", len(fb_bytes), lat_fb, DEFAULT_EDGE_TTS_VOICE)
                    return fb_bytes, lat_fb
            except Exception:
                pass
        raise VoiceServiceError(f"Edge-TTS failed: {exc}") from exc


async def synthesize_speech_elevenlabs(
    clean_text: str,
    voice_id: Optional[str] = None,
) -> Tuple[bytes, int]:
    """Synthesize text via ElevenLabs REST API."""
    if not settings.ELEVENLABS_API_KEY:
        raise VoiceServiceError("ELEVENLABS_API_KEY is not configured")

    vid = (voice_id or "").strip() or DEFAULT_ELEVENLABS_VOICE_ID
    url = f"https://api.elevenlabs.io/v1/text-to-speech/{vid}?output_format=mp3_44100_128"
    headers = {
        "xi-api-key": settings.ELEVENLABS_API_KEY,
        "Content-Type": "application/json",
        "Accept": "audio/mpeg",
    }
    payload = {
        "text": clean_text[:1200],
        "model_id": DEFAULT_ELEVENLABS_MODEL_ID,
        "voice_settings": {"stability": 0.5, "similarity_boost": 0.75},
    }

    t0 = time.monotonic()
    client = _get_client()
    resp = await client.post(url, headers=headers, json=payload)
    latency_ms = int((time.monotonic() - t0) * 1000)

    if resp.status_code == 200 and len(resp.content) > 100:
        logger.info("ElevenLabs tts ok: %d bytes (%dms)", len(resp.content), latency_ms)
        return resp.content, latency_ms

    raise VoiceServiceError(f"ElevenLabs returned {resp.status_code}: {resp.text[:120]}")


async def synthesize_speech_deepgram(
    clean_text: str,
    model: str = DEFAULT_DEEPGRAM_TTS_MODEL,
) -> Tuple[bytes, int]:
    """Synthesize text to MP3 audio bytes using Deepgram Aura REST API."""
    if not settings.DEEPGRAM_API_KEY:
        raise VoiceServiceError("DEEPGRAM_API_KEY is not configured")

    url = f"https://api.deepgram.com/v1/speak?model={model}"
    headers = {
        "Authorization": f"Token {settings.DEEPGRAM_API_KEY}",
        "Content-Type": "application/json",
    }
    payload = {"text": clean_text[:1200]}

    t0 = time.monotonic()
    client = _get_client()
    resp = await client.post(url, headers=headers, json=payload)
    latency_ms = int((time.monotonic() - t0) * 1000)

    if resp.status_code != 200:
        raise VoiceServiceError(f"Deepgram Aura TTS returned {resp.status_code}: {resp.text[:100]}")

    audio_bytes = resp.content
    logger.info("Deepgram Aura tts ok: %d bytes (%dms)", len(audio_bytes), latency_ms)
    return audio_bytes, latency_ms


# Edge-TTS circuit breaker: brief 15s cooldown on transient failure so next turns stay Indian voice
_edge_cooldown_until: float = 0.0
EDGE_COOLDOWN_SECONDS: float = 15.0

# In-memory TTS audio cache: bounded LRU (max 64 entries), 0ms response on repeated or pre-fetched lines
_TTS_CACHE: Dict[str, Tuple[bytes, float]] = {}
_MAX_TTS_CACHE_ENTRIES = 64


async def synthesize_speech(
    text: str,
    voice_id: Optional[str] = None,
    rate: Optional[str] = None,
) -> Tuple[bytes, int, str]:
    """
    Synthesize text to MP3 audio bytes.
    Priority:
    1. Edge-TTS (en-IN-NeerjaNeural or custom voice like en-IN-PrabhatNeural).
    2. ElevenLabs (flash v2.5): if key set and not on its 30-min quota cooldown.
    3. Deepgram Aura (aura-asteria-en): final fallback.
    Returns: (audio_bytes, latency_ms, provider_name)
    """
    global _elevenlabs_cooldown_until, _edge_cooldown_until
    clean_text = sanitize_for_tts(text)
    if not clean_text:
        raise ValueError("Text cannot be empty for speech synthesis")

    now = time.monotonic()

    # Determine Edge-TTS voice (supports en-IN-NeerjaNeural, en-IN-PrabhatNeural, etc.)
    target_voice = voice_id if (voice_id and ("Neural" in voice_id or "-" in voice_id)) else DEFAULT_EDGE_TTS_VOICE
    eff_rate = rate or "+0%"
    cache_key = f"{target_voice}:{eff_rate}:{clean_text}"

    # In-memory audio cache check (0ms delivery)
    cached = _TTS_CACHE.get(cache_key)
    if cached is not None and (now - cached[1]) < 900.0:
        return cached[0], 5, "edge-tts"

    def _eleven_ok() -> bool:
        return bool(settings.ELEVENLABS_API_KEY) and time.monotonic() >= _elevenlabs_cooldown_until

    has_fallback = _eleven_ok() or bool(settings.DEEPGRAM_API_KEY)

    # 1. Primary: Edge-TTS (skipped while cooling down, unless it is the only option left)
    if time.monotonic() >= _edge_cooldown_until or not has_fallback:
        try:
            audio, lat = await synthesize_speech_edge_tts(clean_text, voice=target_voice, rate=rate)
            _edge_cooldown_until = 0.0
            if len(_TTS_CACHE) >= _MAX_TTS_CACHE_ENTRIES:
                oldest_key = min(_TTS_CACHE, key=lambda k: _TTS_CACHE[k][1])
                _TTS_CACHE.pop(oldest_key, None)
            _TTS_CACHE[cache_key] = (audio, now)
            return audio, lat, "edge-tts"
        except Exception as exc:
            if has_fallback:
                _edge_cooldown_until = time.monotonic() + EDGE_COOLDOWN_SECONDS
            logger.warning("Primary Edge-TTS failed (%s). Cooldown %.0fs; trying fallbacks...", exc, EDGE_COOLDOWN_SECONDS)

    # 2. Secondary: ElevenLabs (30-min cooldown on failure)
    if _eleven_ok():
        try:
            audio, lat = await synthesize_speech_elevenlabs(clean_text, voice_id)
            _elevenlabs_cooldown_until = 0.0
            return audio, lat, "elevenlabs"
        except Exception as exc:
            _elevenlabs_cooldown_until = time.monotonic() + ELEVENLABS_COOLDOWN_SECONDS
            logger.warning("ElevenLabs TTS failed (%s). Set 30m cooldown. Falling back to Deepgram Aura...", exc)

    # 3. Tertiary: Deepgram Aura
    if settings.DEEPGRAM_API_KEY:
        try:
            audio, lat = await synthesize_speech_deepgram(clean_text)
            return audio, lat, "deepgram-aura"
        except Exception as exc:
            logger.error("Deepgram Aura TTS fallback also failed: %s", exc)
            raise VoiceServiceError(f"All TTS providers failed: {exc}") from exc

    raise VoiceServiceError("No working TTS provider configured (Edge-TTS, ElevenLabs, Deepgram all failed)")
