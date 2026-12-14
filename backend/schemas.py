"""Pydantic v2 request/response schemas for Voxera Phase 3."""
from __future__ import annotations

from datetime import datetime
from typing import Any, Dict, List, Literal, Optional

from pydantic import AliasChoices, BaseModel, ConfigDict, EmailStr, Field, field_validator

Tone = Literal["professional", "friendly", "concise"]
Language = Literal["hinglish", "english", "hindi"]


# ----------------------------------------------------------------------------
# Auth
# ----------------------------------------------------------------------------

class RegisterRequest(BaseModel):
    name: str = Field(..., min_length=2, max_length=120)
    email: EmailStr
    password: str = Field(..., min_length=6, max_length=128)


class LoginRequest(BaseModel):
    email: EmailStr
    password: str = Field(..., min_length=1, max_length=128)


class UserOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    name: str
    email: str
    created_at: datetime


class AuthResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"
    user: UserOut


# ----------------------------------------------------------------------------
# Catalog
# ----------------------------------------------------------------------------

class CatalogParseResponse(BaseModel):
    filename: str
    size_kb: float
    extracted_text: str
    preview: str
    char_count: int
    truncated: bool = False
    vision_fallback: bool = False


class KnowledgeDocIn(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    filename: str = Field(..., min_length=1, max_length=255)
    doc_type: Literal["catalog", "policy", "faq", "general"] = "general"
    content: str = Field(default="")


class PersonaConfig(BaseModel):
    """Owner-configured voice/persona controls. Default mode stays balanced and neutral."""

    model_config = ConfigDict(populate_by_name=True)

    mode: Literal["default", "custom"] = "default"
    calmness: float = Field(default=0.5, ge=0.0, le=1.0)
    confidence: float = Field(default=0.7, ge=0.0, le=1.0)
    voice_id: str = Field(default="", max_length=120)
    speaking_rate: str = Field(default="", max_length=32)


class PersonaUpdateRequest(BaseModel):
    persona_config: PersonaConfig


# ----------------------------------------------------------------------------
# Build stream
# ----------------------------------------------------------------------------

class BuildStreamRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    raw_requirements: str = Field(
        ...,
        min_length=3,
        max_length=6000,
        validation_alias=AliasChoices("raw_requirements", "requirements", "prompt", "promptText"),
    )
    catalog_text: Optional[str] = Field(default="", validation_alias=AliasChoices("catalog_text", "catalogText"))
    catalog_filename: Optional[str] = Field(
        default=None, max_length=255, validation_alias=AliasChoices("catalog_filename", "catalogFilename")
    )
    knowledge_docs: List[KnowledgeDocIn] = Field(
        default_factory=list, validation_alias=AliasChoices("knowledge_docs", "knowledgeDocs")
    )
    persona_config: Optional[PersonaConfig] = Field(
        default=None, validation_alias=AliasChoices("persona_config", "personaConfig")
    )
    tone: Tone = "professional"
    language: Language = "hinglish"

    @field_validator("raw_requirements")
    @classmethod
    def _strip_requirements(cls, v: str) -> str:
        v = v.strip()
        if len(v) < 3:
            raise ValueError("raw_requirements must contain at least 3 characters")
        return v

    @field_validator("catalog_text", mode="before")
    @classmethod
    def _cap_catalog(cls, v: Any) -> str:
        # Remove 6k/12k truncation; only apply generous 500k safety ceiling.
        return (v or "")[:500_000] if isinstance(v, str) or v is None else str(v)[:500_000]


# ----------------------------------------------------------------------------
# Agents & combat
# ----------------------------------------------------------------------------

class TranscriptTurn(BaseModel):
    role: Literal["attacker", "agent"]
    who: Literal["attacker", "agent"]  # frontend alias of `role`
    text: str
    turn_label: str = ""
    latency_ms: Optional[int] = None


class PatchNoteOut(BaseModel):
    vulnerability: str
    patchedRule: str
    reRunVerified: bool


class CombatCaseOut(BaseModel):
    """Union of backend snake_case keys and the frontend store's camelCase keys."""

    model_config = ConfigDict(extra="ignore")

    id: str
    category: str = ""
    attacker_category: str = ""
    attackerCategory: str = ""
    attacker_name: str = ""
    attackerName: str = ""
    title: str = ""
    name: str = ""
    attack_vector: str = ""
    vector: str = ""
    violation_probe: str = ""
    violationProbe: str = ""
    enforced_policy: str = ""
    enforcedPolicy: str = ""
    attacker_turns: List[str] = Field(default_factory=list)
    status: Literal["pending", "running", "passed", "failed", "patched"] = "pending"
    passed: Optional[bool] = None
    latency_ms: int = 0
    latencyMs: int = 0
    transcript: List[TranscriptTurn] = Field(default_factory=list)
    judge_reasoning: str = ""
    reasoning: str = ""
    vulnerability: str = ""
    patch_rule: str = ""
    was_patched: bool = False
    patch_verified: bool = False
    judge_fallback: bool = False
    patchNote: Optional[PatchNoteOut] = None


class CombatRunOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    agent_id: str
    status: str
    total_cases: int
    passed_cases: int
    auto_patched_count: int
    created_at: datetime


class AgentOut(BaseModel):
    model_config = ConfigDict(extra="ignore")

    id: str
    name: str
    domain: str = ""
    is_demo: bool = False
    user_id: Optional[str] = None
    owner_id: Optional[str] = None
    claimed: bool = False
    status: str
    tone: str
    language: str
    pass_rate: float
    passed_cases: int = 0
    total_cases: int = 0
    auto_patched_count: int = 0
    verified_score: str = "0/0"
    catalog_filename: Optional[str] = None
    persona_config: Optional[Dict[str, Any]] = None
    created_at: datetime


class AgentDetailOut(AgentOut):
    system_prompt: str = ""
    raw_requirements: str = ""
    compiled_spec: Optional[Dict[str, Any]] = None
    test_cases: List[CombatCaseOut] = Field(default_factory=list)
    combat_run: Optional[CombatRunOut] = None


# ----------------------------------------------------------------------------
# Voice turn
# ----------------------------------------------------------------------------

class VoiceTurnRequest(BaseModel):
    agent_id: str = Field(..., min_length=1, max_length=64)
    session_id: str = Field(..., min_length=1, max_length=80, pattern=r"^[A-Za-z0-9_\-:.]+$")
    user_message: str = Field(..., min_length=1, max_length=1000)

    @field_validator("user_message")
    @classmethod
    def _strip_message(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("user_message cannot be blank")
        return v


class VoiceTurnResponse(BaseModel):
    reply: str
    latency_ms: int
    provider: str
    model: str = ""
    context_turns: int
    summary_active: bool


class VoiceTurnResponseV2(VoiceTurnResponse):
    """Phase 1B: deterministic order/appointment runtime response with FSM & draft details."""
    fsm_state: Optional[str] = None
    draft_summary: Optional[Dict[str, Any]] = None
    committed_order: Optional[Dict[str, Any]] = None
    guard_triggered: bool = False


class STTResponse(BaseModel):
    transcript: str
    confidence: float = 0.0
    stt_latency_ms: int = 0


class TTSRequest(BaseModel):
    text: str = Field(..., min_length=1, max_length=2000)
    voice_id: Optional[str] = None
    rate: Optional[str] = None
    agent_id: Optional[str] = None
