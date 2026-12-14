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
import os
import re
import time
from typing import Dict, Optional, Tuple

import edge_tts
import httpx

from backend.config import settings

logger = logging.getLogger("voxera.voice_io")

# Tested & verified working natural female voices
DEFAULT_EDGE_TTS_VOICE = "hi-IN-SwaraNeural"          # Crisp, natural bilingual Indian Hinglish voice
DEFAULT_EDGE_TTS_RATE = "+12%"                        # Crisp conversational telephone tempo
DEFAULT_ELEVENLABS_VOICE_ID = "EXAVITQu4vr4xnSDxMaL"  # Sarah - Confident female
DEFAULT_ELEVENLABS_MODEL_ID = "eleven_flash_v2_5"      # Multilingual v2.5
DEFAULT_DEEPGRAM_TTS_MODEL = "aura-asteria-en"         # Conversational female

STRICT_INDIAN_VOICE = os.getenv("VOXERA_TTS_STRICT_INDIAN", "1").strip().lower() not in ("0", "false", "no", "off")
STT_BUDGET_MODE = os.getenv("VOXERA_STT_BUDGET_MODE", "0").strip().lower() in ("1", "true", "yes", "on")
STT_BUDGET_MAX_BYTES = int(os.getenv("VOXERA_STT_BUDGET_MAX_BYTES", str(512 * 1024)))
_INDIAN_VOICE_RE = re.compile(r"^(hi|en)-IN-\w+Neural$")
EDGE_ATTEMPT_TIMEOUT_S = 6.0  # per attempt; 2 attempts max

_WHISPER_PROMPT = ("Indian Hinglish customer conversation in Roman script: bhaiya menu mein kya hai, "
                   "price kitna hai, booking, service, order, table, rate.")


def _resolve_edge_voice(voice_id: Optional[str]) -> str:
    v = (voice_id or "").strip()
    if STRICT_INDIAN_VOICE:
        return v if _INDIAN_VOICE_RE.match(v) else DEFAULT_EDGE_TTS_VOICE
    return v if (v and ("Neural" in v or "-" in v)) else DEFAULT_EDGE_TTS_VOICE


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
            timeout=httpx.Timeout(15.0, connect=4.0),
            limits=httpx.Limits(max_keepalive_connections=20, max_connections=50, keepalive_expiry=8.0),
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

    # 2. Symbols & ranges to spoken words
    t = re.sub(r"(\d+)\s*[-–—]\s*(\d+)", r"\1 se \2", t)  # 35-45 -> 35 se 45
    t = re.sub(r"(\w+)\s*/\s*(\w+)", r"\1 ya \2", t)      # Cash/UPI -> Cash ya UPI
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
    budget_mode: bool = False,
) -> Tuple[str, float, int]:
    """Transcribes audio using Groq Whisper large-v3-turbo with Hinglish priming."""
    if not settings.GROQ_API_KEY:
        raise VoiceServiceError("GROQ_API_KEY is not configured")

    if budget_mode and len(file_bytes) > STT_BUDGET_MAX_BYTES:
        file_bytes = file_bytes[:STT_BUDGET_MAX_BYTES]

    url = "https://api.groq.com/openai/v1/audio/transcriptions"
    headers = {"Authorization": f"Bearer {settings.GROQ_API_KEY}"}
    client = _get_client()

    # Determine extension
    ext = _ext_for(content_type)
    files = {"file": (f"audio.{ext}", file_bytes, content_type)}
    data = {
        "model": "whisper-large-v3-turbo",
        "temperature": "0",
        "response_format": "json" if budget_mode else "verbose_json",
        "prompt": _WHISPER_PROMPT,
    }

    t0 = time.monotonic()
    resp = await client.post(url, headers=headers, files=files, data=data,
                             timeout=httpx.Timeout(4.0, connect=2.0))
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
        if avg_no_speech > 0.3 and len(clean_lower) >= 8 and clean_lower in _WHISPER_PROMPT.lower():
            logger.info("Filtered Whisper prompt-echo (no_speech=%.2f): %r", avg_no_speech, transcript)
            return "", 0.0, latency_ms

    confidence = 0.95
    logger.info("Groq Whisper ok: %r (%dms)", transcript, latency_ms)
    return transcript, confidence, latency_ms


async def transcribe_audio_deepgram(
    file_bytes: bytes,
    content_type: str = "audio/webm",
    budget_mode: bool = False,
) -> Tuple[str, float, int]:
    """Fallback STT using Deepgram nova-3 multilingual or nova-2 (budget mode uses nova-2 directly)."""
    if not settings.DEEPGRAM_API_KEY:
        raise VoiceServiceError("DEEPGRAM_API_KEY is not configured")

    if budget_mode and len(file_bytes) > STT_BUDGET_MAX_BYTES:
        file_bytes = file_bytes[:STT_BUDGET_MAX_BYTES]

    # Budget mode skips nova-3 and uses cheaper nova-2 directly
    url = (
        "https://api.deepgram.com/v1/listen?model=nova-2&detect_language=true&smart_format=true"
        if budget_mode
        else "https://api.deepgram.com/v1/listen?model=nova-3&language=multi&smart_format=true"
    )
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
    budget_mode: Optional[bool] = None,
) -> Tuple[str, float, int]:
    """
    Primary STT router:
    Tries Groq Whisper first (<800ms, primed for Indian Hinglish).
    Falls back to Deepgram if Groq fails or unconfigured.
    """
    if not file_bytes or len(file_bytes) < 800:
        return "", 0.0, 0
    content_type = (content_type or "audio/webm").split(";")[0].strip() or "audio/webm"
    use_budget = STT_BUDGET_MODE if budget_mode is None else bool(budget_mode)

    # 1. Groq Whisper Large v3 Turbo
    if settings.GROQ_API_KEY:
        try:
            return await transcribe_audio_groq_whisper(file_bytes, content_type, budget_mode=use_budget)
        except Exception as exc:
            logger.warning("Groq Whisper failed (%s). Failing over to Deepgram...", exc)

    # 2. Deepgram Fallback
    if settings.DEEPGRAM_API_KEY:
        return await transcribe_audio_deepgram(file_bytes, content_type, budget_mode=use_budget)

    raise VoiceServiceError("No STT provider configured (set GROQ_API_KEY or DEEPGRAM_API_KEY).")


# ----------------------------------------------------------------------------
# TTS Synthesis (Edge-TTS Primary -> ElevenLabs -> Deepgram Aura)
# ----------------------------------------------------------------------------

_edge_semaphore: Optional[asyncio.Semaphore] = None


def _get_edge_semaphore() -> asyncio.Semaphore:
    global _edge_semaphore
    if _edge_semaphore is None:
        _edge_semaphore = asyncio.Semaphore(2)
    return _edge_semaphore


async def _edge_attempt(text: str, voice: str, rate: str, timeout: float) -> bytes:
    sem = _get_edge_semaphore()
    async with sem:
        async def _run() -> bytes:
            comm = edge_tts.Communicate(text, voice, rate=rate)
            buf = bytearray()
            async for chunk in comm.stream():
                if chunk["type"] == "audio":
                    buf.extend(chunk["data"])
            return bytes(buf)

        audio = await asyncio.wait_for(_run(), timeout=timeout)
        if len(audio) < 100:
            raise VoiceServiceError("Edge-TTS returned empty audio")
        return audio


def _gtts_sync(text: str) -> bytes:
    from gtts import gTTS
    fp = io.BytesIO()
    tts = gTTS(text=text, lang="hi", tld="co.in")
    tts.write_to_fp(fp)
    return fp.getvalue()


async def synthesize_speech_gtts(clean_text: str) -> Tuple[bytes, int]:
    """Server-side Indian fallback (gTTS lang=hi, tld=co.in) if Edge-TTS fails."""
    t0 = time.monotonic()
    try:
        audio = await asyncio.to_thread(_gtts_sync, clean_text)
        latency_ms = int((time.monotonic() - t0) * 1000)
        if len(audio) < 100:
            raise VoiceServiceError("gTTS returned empty audio")
        logger.info("gTTS Indian fallback ok: %d bytes (%dms)", len(audio), latency_ms)
        return audio, latency_ms
    except Exception as exc:
        raise VoiceServiceError(f"gTTS fallback failed: {exc}") from exc


async def synthesize_speech_edge_tts(
    clean_text: str,
    voice: str = DEFAULT_EDGE_TTS_VOICE,
    rate: Optional[str] = None,
    timeout: float = EDGE_ATTEMPT_TIMEOUT_S,
) -> Tuple[bytes, int]:
    """Edge-TTS with ONE immediate retry fresh websocket, same (Indian) voice."""
    t0 = time.monotonic()
    eff_rate = rate or "+0%"
    last_exc: Optional[BaseException] = None
    for attempt in (1, 2):
        try:
            audio = await _edge_attempt(clean_text, voice, eff_rate, timeout)
            latency_ms = int((time.monotonic() - t0) * 1000)
            logger.info("Edge-TTS ok: %d bytes (%dms, voice=%s, rate=%s, attempt=%d)",
                        len(audio), latency_ms, voice, eff_rate, attempt)
            return audio, latency_ms
        except Exception as exc:  # noqa: BLE001
            last_exc = exc
            logger.warning(
                "Edge-TTS attempt %d/2 failed (voice=%s, rate=%s, chars=%d, text=%r): %s: %s",
                attempt, voice, eff_rate, len(clean_text), clean_text[:60], type(exc).__name__, exc,
            )
            if attempt == 1:
                await asyncio.sleep(0.15)

    if voice != DEFAULT_EDGE_TTS_VOICE:  # preserved: custom voice -> locked default voice
        try:
            audio = await _edge_attempt(clean_text, DEFAULT_EDGE_TTS_VOICE, eff_rate, timeout)
            return audio, int((time.monotonic() - t0) * 1000)
        except Exception:  # noqa: BLE001
            pass
    raise VoiceServiceError(f"Edge-TTS failed: {type(last_exc).__name__}: {last_exc}") from last_exc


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

# In-memory TTS audio cache: bounded LRU (max 256 entries, 1h TTL), 0ms response on repeated or pre-fetched lines
_TTS_CACHE: Dict[str, Tuple[bytes, float]] = {}
_MAX_TTS_CACHE_ENTRIES = 256
_TTS_CACHE_TTL_SECONDS = 3600.0


def _cache_tts_put(cache_key: str, audio: bytes, now: float) -> None:
    if len(_TTS_CACHE) >= _MAX_TTS_CACHE_ENTRIES:
        oldest_key = min(_TTS_CACHE, key=lambda k: _TTS_CACHE[k][1])
        _TTS_CACHE.pop(oldest_key, None)
    _TTS_CACHE[cache_key] = (audio, now)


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

    # Determine Edge-TTS voice (supports hi-IN-SwaraNeural, hi-IN-MadhurNeural, etc.)
    target_voice = _resolve_edge_voice(voice_id)
    eff_rate = rate or DEFAULT_EDGE_TTS_RATE
    cache_key = f"{target_voice}:{eff_rate}:{clean_text}"

    # In-memory audio cache check (0ms delivery)
    cached = _TTS_CACHE.get(cache_key)
    if cached is not None and (now - cached[1]) < _TTS_CACHE_TTL_SECONDS:
        return cached[0], 5, "edge-tts"

    def _eleven_ok() -> bool:
        return bool(settings.ELEVENLABS_API_KEY) and time.monotonic() >= _elevenlabs_cooldown_until

    strict = STRICT_INDIAN_VOICE
    has_fallback = (not strict) and (_eleven_ok() or bool(settings.DEEPGRAM_API_KEY))

    # 1. Primary: Edge-TTS (skipped while cooling down, unless it is the only option left)
    if time.monotonic() >= _edge_cooldown_until or not has_fallback:
        try:
            audio, lat = await synthesize_speech_edge_tts(clean_text, voice=target_voice, rate=eff_rate)
            _edge_cooldown_until = 0.0
            _cache_tts_put(cache_key, audio, now)
            return audio, lat, "edge-tts"
        except Exception as exc:
            if has_fallback:
                _edge_cooldown_until = time.monotonic() + EDGE_COOLDOWN_SECONDS
            logger.warning("Primary Edge-TTS failed (%s). Cooldown %.0fs; trying fallbacks...", exc, EDGE_COOLDOWN_SECONDS)

    if strict:
        try:
            audio, lat = await synthesize_speech_gtts(clean_text)
            _cache_tts_put(cache_key, audio, now)
            return audio, lat, "gtts"
        except Exception as gtts_err:
            logger.warning("gTTS fallback failed (%s). Raising Indian-voice error.", gtts_err)
            raise VoiceServiceError(
                "Edge-TTS and gTTS unavailable; strict Indian-voice mode blocks English-accent fallbacks "
                "(client falls back to the browser hi-IN voice)"
            ) from gtts_err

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
