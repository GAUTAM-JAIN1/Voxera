"""
Voxera Phase 3 - central settings.

All values come from environment variables (or backend/.env / ./.env locally).
Phase 4 keys (LiveKit / Deepgram / ElevenLabs) are optional and default to empty.
"""
from __future__ import annotations

from pathlib import Path
from typing import List

from pydantic_settings import BaseSettings, SettingsConfigDict

BASE_DIR = Path(__file__).resolve().parent

_PLACEHOLDER_PREFIXES = ("your_", "your-", "changeme", "change-me", "xxx")


def _is_set(value: str) -> bool:
    v = (value or "").strip()
    return bool(v) and not v.lower().startswith(_PLACEHOLDER_PREFIXES)


class Settings(BaseSettings):
    # --- Core infra ---
    DATABASE_URL: str = "postgresql+asyncpg://postgres:postgres@localhost:5432/voxera"
    REDIS_URL: str = ""  # empty -> in-memory context fallback

    # --- LLM providers (OpenAI-compatible endpoints) ---
    GROQ_API_KEY: str = ""
    CEREBRAS_API_KEY: str = ""
    GEMINI_API_KEY: str = ""

    # --- Auth ---
    JWT_SECRET: str = ""
    JWT_ALGORITHM: str = "HS256"
    JWT_EXPIRE_MINUTES: int = 60 * 24 * 7  # 7 days

    # --- CORS (comma-separated list allowed) ---
    FRONTEND_ORIGIN: str = "http://localhost:3000"

    # --- Phase 4 (optional) ---
    LIVEKIT_URL: str = ""
    LIVEKIT_API_KEY: str = ""
    LIVEKIT_API_SECRET: str = ""
    DEEPGRAM_API_KEY: str = ""
    ELEVENLABS_API_KEY: str = ""

    # --- Misc ---
    DEBUG: bool = False

    model_config = SettingsConfigDict(
        env_file=(str(BASE_DIR / ".env"), ".env"),
        env_file_encoding="utf-8",
        extra="ignore",
    )

    @property
    def cors_origins(self) -> List[str]:
        origins = [o.strip().rstrip("/") for o in self.FRONTEND_ORIGIN.split(",") if o.strip()]
        return origins or ["http://localhost:3000"]

    @property
    def has_groq(self) -> bool:
        return _is_set(self.GROQ_API_KEY)

    @property
    def has_cerebras(self) -> bool:
        return _is_set(self.CEREBRAS_API_KEY)

    @property
    def has_gemini(self) -> bool:
        return _is_set(self.GEMINI_API_KEY)

    @property
    def has_redis(self) -> bool:
        return bool(self.REDIS_URL.strip())

    @property
    def has_livekit(self) -> bool:
        return all(_is_set(v) for v in (self.LIVEKIT_URL, self.LIVEKIT_API_KEY, self.LIVEKIT_API_SECRET))

    @property
    def has_deepgram(self) -> bool:
        return _is_set(self.DEEPGRAM_API_KEY)

    @property
    def has_elevenlabs(self) -> bool:
        return _is_set(self.ELEVENLABS_API_KEY)


settings = Settings()
