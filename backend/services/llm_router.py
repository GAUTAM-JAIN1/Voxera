"""
Multi-provider LLM router (all providers via openai.AsyncOpenAI, OpenAI-compatible endpoints).

Providers : Cerebras, Groq, Gemini
Profiles  : voice_realtime, builder_and_judge, combat_worker (+ summarizer, used by context_memory)
Failover  : on 429, 5xx, timeouts/connection errors (and misconfigured-provider 401/403/404)
Guard     : asyncio.Semaphore(3) around guarded profiles (combat_worker, builder_and_judge)

Phase 1B adds `chat_with_tools(...)`: OpenAI-style tool calling on fast NON-reasoning models for
the voice path, with recovery from Groq's `400 tool_use_failed` (retry once without tools) and a
hard guarantee that `message.reasoning` / <think> content is never returned.
"""
from __future__ import annotations

import asyncio
import itertools
import json
import logging
import re
import time
from dataclasses import dataclass, field
from typing import Any, AsyncIterator, Callable, Dict, List, Optional, Sequence, Tuple, Union

import httpx
import openai
from openai import AsyncOpenAI

from backend.config import settings

logger = logging.getLogger("voxera.llm_router")

Message = Dict[str, str]
JSONPayload = Union[Dict[str, Any], List[Any]]

# ----------------------------------------------------------------------------
# Providers & targets
# ----------------------------------------------------------------------------


@dataclass(frozen=True)
class ProviderSpec:
    name: str
    base_url: str
    key_getter: Callable[[], str]


PROVIDERS: Dict[str, ProviderSpec] = {
    "cerebras": ProviderSpec("cerebras", "https://api.cerebras.ai/v1", lambda: settings.CEREBRAS_API_KEY),
    "groq": ProviderSpec("groq", "https://api.groq.com/openai/v1", lambda: settings.GROQ_API_KEY),
    "gemini": ProviderSpec(
        "gemini", "https://generativelanguage.googleapis.com/v1beta/openai/", lambda: settings.GEMINI_API_KEY
    ),
}


@dataclass(frozen=True)
class Target:
    provider: str
    model: str

    @property
    def label(self) -> str:
        return f"{self.provider}:{self.model}"


CEREBRAS_70B = Target("cerebras", "llama-3.3-70b")
GROQ_20B = Target("groq", "openai/gpt-oss-20b")
GROQ_QWEN = Target("groq", "qwen/qwen3.8-27b")
GROQ_120B = Target("groq", "openai/gpt-oss-120b")
GROQ_70B = Target("groq", "llama-3.3-70b-versatile")
GROQ_8B = Target("groq", "llama-3.1-8b-instant")
GROQ_SCOUT = Target("groq", "meta-llama/llama-4-scout-17b-16e-instruct")
GEMINI_FLASH = Target("gemini", "gemini-2.5-flash")
GEMINI_FLASH_LITE = Target("gemini", "gemini-2.5-flash-lite")
GEMMA4_31B = Target("gemini", "gemma-4-31b-it")
GEMMA4_26B = Target("gemini", "gemma-4-26b-a4b-it")

VOICE_REALTIME = "voice_realtime"
BUILDER_AND_JUDGE = "builder_and_judge"
COMBAT_WORKER = "combat_worker"
SUMMARIZER = "summarizer"

PROFILE_CHAINS: Dict[str, Sequence[Target]] = {
    # Voice: fast non-reasoning Groq primary, Gemma 4 26B-A4B MoE / Gemini 2.5 Flash-Lite fallback
    VOICE_REALTIME: (GROQ_20B, GEMMA4_26B, GEMINI_FLASH_LITE, GROQ_120B, GEMINI_FLASH),
    BUILDER_AND_JUDGE: (GEMMA4_31B, GROQ_120B, GROQ_20B, GROQ_QWEN, GROQ_70B, GEMINI_FLASH_LITE, GEMINI_FLASH, CEREBRAS_70B),
    COMBAT_WORKER: (GROQ_20B, GEMMA4_26B, GROQ_QWEN, GROQ_120B, GROQ_70B, CEREBRAS_70B, GEMINI_FLASH_LITE, GEMINI_FLASH),
    SUMMARIZER: (GROQ_8B, GEMINI_FLASH_LITE, GROQ_20B, CEREBRAS_70B, GEMINI_FLASH),
}

# Tool-calling chains: verified active models on Groq + Gemini Flash-Lite / Gemma 4 26B-A4B fallbacks.
# reasoning_effort="low" keeps gpt-oss-20b/120b fast; reasoning_effort="none" disables thinking on Gemini voice calls.
VOICE_TOOL_CHAIN: Sequence[Target] = (GROQ_20B, GEMINI_FLASH_LITE, GEMMA4_26B, GROQ_120B, GEMINI_FLASH)
VOICE_FAST_TEXT_CHAIN: Sequence[Target] = (GROQ_20B, GEMMA4_26B, GEMINI_FLASH_LITE, GROQ_120B, GEMINI_FLASH)
TOOL_CHAINS: Dict[str, Sequence[Target]] = {VOICE_REALTIME: VOICE_TOOL_CHAIN}

DEFAULT_TIMEOUTS: Dict[str, float] = {
    VOICE_REALTIME: 6.0,
    BUILDER_AND_JUDGE: 45.0,
    COMBAT_WORKER: 25.0,
    SUMMARIZER: 15.0,
}

# Voice stays un-throttled for latency; bulk/parallel profiles share the concurrency cap.
GUARDED_PROFILES = {COMBAT_WORKER, BUILDER_AND_JUDGE}
MAX_CONCURRENCY = 3

_semaphore: Optional[asyncio.Semaphore] = None
_rr_counter = itertools.count()
_clients: Dict[str, AsyncOpenAI] = {}
_cooldown_until: Dict[str, float] = {}


class LLMRouterError(RuntimeError):
    """Raised when every provider in the chain failed or none is configured."""


class LLMJSONError(LLMRouterError):
    """Raised when no valid JSON could be extracted from the model output."""


@dataclass
class LLMResult:
    text: str
    provider: str
    model: str
    latency_ms: int
    attempts: int


@dataclass
class ToolCall:
    id: str
    name: str
    arguments: Dict[str, Any]
    raw_arguments: str = ""
    parse_error: bool = False  # arguments were not valid JSON / name not in the offered tools


@dataclass
class ToolChatResult:
    text: str
    tool_calls: List[ToolCall]
    provider: str
    model: str
    latency_ms: int
    attempts: int = 1
    recovered: bool = False  # True when tool_use_failed was recovered by a no-tools retry

    def assistant_message(self) -> Dict[str, Any]:
        """The assistant turn to append to the conversation before the tool-result messages."""
        msg: Dict[str, Any] = {"role": "assistant", "content": self.text or None}
        if self.tool_calls:
            msg["tool_calls"] = [
                {"id": c.id, "type": "function",
                 "function": {"name": c.name, "arguments": c.raw_arguments or json.dumps(c.arguments)}}
                for c in self.tool_calls
            ]
        return msg


def _get_semaphore() -> asyncio.Semaphore:
    global _semaphore
    if _semaphore is None:
        _semaphore = asyncio.Semaphore(MAX_CONCURRENCY)
    return _semaphore


def _is_configured(provider: str) -> bool:
    key = PROVIDERS[provider].key_getter()
    k = (key or "").strip()
    return bool(k) and not k.lower().startswith(("your_", "your-", "changeme"))


def _get_client(provider: str) -> AsyncOpenAI:
    client = _clients.get(provider)
    if client is None:
        spec = PROVIDERS[provider]
        client = AsyncOpenAI(
            api_key=spec.key_getter().strip(),
            base_url=spec.base_url,
            max_retries=0,  # the router owns retries/failover
            timeout=30.0,
        )
        _clients[provider] = client
    return client


def _filter_chain(chain: Sequence[Target]) -> List[Target]:
    configured = [t for t in chain if _is_configured(t.provider)]
    if not configured:
        return []

    now = time.monotonic()
    available = [t for t in configured if _cooldown_until.get(t.label, 0.0) <= now]
    # If everything is cooling down, still try the full configured chain.
    return available or configured


def _chain_for(profile: str) -> List[Target]:
    if profile not in PROFILE_CHAINS:
        raise ValueError(f"Unknown LLM profile: {profile!r}")
    return _filter_chain(PROFILE_CHAINS[profile])


# ----------------------------------------------------------------------------
# Error classification
# ----------------------------------------------------------------------------


def _status_of(exc: BaseException) -> Optional[int]:
    return exc.status_code if isinstance(exc, openai.APIStatusError) else None


def _should_failover(exc: BaseException) -> bool:
    if isinstance(exc, (openai.APIConnectionError, asyncio.TimeoutError, httpx.TransportError)):
        return True  # APITimeoutError subclasses APIConnectionError
    status = _status_of(exc)
    if status is None:
        return False
    # 400/413/422: one provider rejecting params must fail over, not kill the whole voice turn.
    return status in (400, 401, 403, 404, 408, 409, 413, 422, 429) or status >= 500


def _cooldown_seconds(exc: BaseException) -> float:
    status = _status_of(exc)
    if status == 429:
        retry_after = None
        try:
            retry_after = float(exc.response.headers.get("retry-after", ""))  # type: ignore[attr-defined]
        except Exception:
            pass
        return min(max(retry_after or 2.0, 1.0), 5.0)
    if status in (401, 403, 404):
        return 120.0
    return 5.0


def _clean_text(text: str) -> str:
    cleaned = re.sub(r"<think>.*?</think>", "", text or "", flags=re.DOTALL | re.IGNORECASE).strip()
    # Strip unclosed <think> tag if model was truncated mid-thought
    if "<think>" in cleaned.lower():
        cleaned = re.sub(r"<think>.*", "", cleaned, flags=re.DOTALL | re.IGNORECASE).strip()
    # Strip any leading thought/reasoning preamble if an LLM spits it out in text
    cleaned = re.sub(r"^(?:Thought|Reasoning|Chain-of-thought|Scratchpad):\s*.*?\n\n", "", cleaned, flags=re.DOTALL | re.IGNORECASE).strip()
    return cleaned


# ----------------------------------------------------------------------------
# Core calls
# ----------------------------------------------------------------------------


async def _call_once(
    target: Target,
    messages: List[Message],
    *,
    temperature: float,
    max_tokens: int,
    json_mode: bool,
    timeout: float,
    disable_thinking: bool = False,
) -> str:
    client = _get_client(target.provider)
    kwargs: Dict[str, Any] = dict(
        model=target.model,
        messages=messages,
        temperature=temperature,
        max_tokens=max_tokens,
        timeout=timeout,
    )
    if json_mode:
        kwargs["response_format"] = {"type": "json_object"}
        if target.provider == "gemini" and "gemma-4-31b" in target.model:
            kwargs["reasoning_effort"] = "low"
    elif target.provider == "groq" and "gpt-oss" in target.model:
        kwargs["extra_body"] = {"reasoning_effort": "low"}
    elif target.provider == "groq" and "qwen" in target.model:
        kwargs["extra_body"] = {"reasoning_effort": "none"}  # qwen3 accepts none/default, not low
    elif disable_thinking and target.provider == "gemini":
        kwargs["reasoning_effort"] = "none"
    elif target.provider == "gemini" and "gemma-4-31b" in target.model:
        kwargs["reasoning_effort"] = "low"

    async def _create() -> Any:
        return await asyncio.wait_for(client.chat.completions.create(**kwargs), timeout=timeout + 1.0)

    try:
        resp = await _create()
    except openai.BadRequestError:
        if not json_mode and "extra_body" not in kwargs and "reasoning_effort" not in kwargs:
            raise
        # Some models reject response_format / reasoning_effort; retry once without them.
        kwargs.pop("response_format", None)
        kwargs.pop("extra_body", None)
        kwargs.pop("reasoning_effort", None)
        resp = await _create()

    msg = resp.choices[0].message if resp.choices else None
    content = ""
    if msg:
        # STRICT RULE: msg.content is the final user-facing response.
        # NEVER fall back to internal reasoning/monologue tokens for voice!
        content = msg.content or ""
    return _clean_text(content or "")


async def _run_chain(
    chain: List[Target],
    messages: List[Message],
    *,
    temperature: float,
    max_tokens: int,
    json_mode: bool,
    timeout: float,
    disable_thinking: bool = False,
) -> LLMResult:
    errors: List[str] = []
    for attempt, target in enumerate(chain, start=1):
        started = time.monotonic()
        try:
            text = await _call_once(
                target, messages, temperature=temperature, max_tokens=max_tokens,
                json_mode=json_mode, timeout=timeout, disable_thinking=disable_thinking,
            )
            if not text:
                raise openai.APIConnectionError(request=httpx.Request("POST", PROVIDERS[target.provider].base_url))
            latency = int((time.monotonic() - started) * 1000)
            logger.info("llm ok %s in %dms (attempt %d)", target.label, latency, attempt)
            return LLMResult(text=text, provider=target.provider, model=target.model,
                             latency_ms=latency, attempts=attempt)
        except Exception as exc:  # noqa: BLE001
            errors.append(f"{target.label}: {type(exc).__name__}: {str(exc)[:160]}")
            if not _should_failover(exc):
                logger.error("llm non-retryable on %s: %s", target.label, exc)
                raise LLMRouterError(f"Non-retryable error on {target.label}: {exc}") from exc
            _cooldown_until[target.label] = time.monotonic() + _cooldown_seconds(exc)
            logger.warning("llm failover from %s: %s", target.label, type(exc).__name__)

    raise LLMRouterError("All providers failed: " + " | ".join(errors))


async def chat_completion(
    profile: str,
    messages: List[Message],
    *,
    temperature: float = 0.3,
    max_tokens: int = 1024,
    json_mode: bool = False,
    timeout: Optional[float] = None,
) -> LLMResult:
    chain = _chain_for(profile)
    if not chain:
        raise LLMRouterError("No LLM provider configured (set GROQ_API_KEY, CEREBRAS_API_KEY or GEMINI_API_KEY).")
    eff_timeout = timeout if timeout is not None else DEFAULT_TIMEOUTS[profile]
    kwargs = dict(
        temperature=temperature,
        max_tokens=max_tokens,
        json_mode=json_mode,
        timeout=eff_timeout,
        disable_thinking=(profile == VOICE_REALTIME),
    )

    if profile in GUARDED_PROFILES:
        async with _get_semaphore():
            return await _run_chain(chain, messages, **kwargs)
    return await _run_chain(chain, messages, **kwargs)


async def chat_text(profile: str, messages: List[Message], **kwargs: Any) -> str:
    return (await chat_completion(profile, messages, **kwargs)).text


async def chat_json(
    profile: str,
    messages: List[Message],
    *,
    expect: Optional[type] = dict,
    temperature: float = 0.1,
    max_tokens: int = 2048,
    timeout: Optional[float] = None,
    max_attempts: int = 2,
) -> JSONPayload:
    """Chat call that must return JSON. Retries once with a stricter reminder if parsing fails."""
    convo = list(messages)
    last_raw = ""
    for attempt in range(1, max_attempts + 1):
        result = await chat_completion(
            profile, convo, temperature=temperature, max_tokens=max_tokens,
            json_mode=True, timeout=timeout,
        )
        last_raw = result.text
        payload = extract_json_payload(last_raw, expect=expect)
        if payload is not None:
            return payload
        logger.warning("chat_json parse failed (attempt %d) via %s:%s", attempt, result.provider, result.model)
        convo = list(messages) + [
            {"role": "assistant", "content": last_raw[:1500]},
            {"role": "user", "content": "Your reply was not valid JSON. Reply again with ONLY one valid JSON "
                                        "value. No markdown, no code fences, no commentary."},
        ]
    raise LLMJSONError(f"Could not extract JSON from model output: {last_raw[:200]!r}")


async def stream_completion(
    profile: str,
    messages: List[Message],
    *,
    temperature: float = 0.4,
    max_tokens: int = 300,
    timeout: Optional[float] = None,
) -> AsyncIterator[str]:
    """Token streaming with failover until the first chunk arrives (mid-stream errors propagate)."""
    chain = _chain_for(profile)
    if not chain:
        raise LLMRouterError("No LLM provider configured.")
    eff_timeout = timeout if timeout is not None else DEFAULT_TIMEOUTS[profile]

    errors: List[str] = []
    for target in chain:
        try:
            client = _get_client(target.provider)
            stream = await asyncio.wait_for(
                client.chat.completions.create(
                    model=target.model, messages=messages, temperature=temperature,
                    max_tokens=max_tokens, stream=True, timeout=eff_timeout,
                ),
                timeout=eff_timeout + 1.0,
            )
            iterator = stream.__aiter__()
            first = await asyncio.wait_for(_next_text_chunk(iterator), timeout=eff_timeout)
        except Exception as exc:  # noqa: BLE001
            errors.append(f"{target.label}: {type(exc).__name__}")
            if not _should_failover(exc):
                raise LLMRouterError(f"Non-retryable error on {target.label}: {exc}") from exc
            _cooldown_until[target.label] = time.monotonic() + _cooldown_seconds(exc)
            logger.warning("stream failover from %s: %s", target.label, type(exc).__name__)
            continue

        if first is not None:
            yield first
        while True:
            chunk = await _next_text_chunk(iterator)
            if chunk is None:
                return
            yield chunk
        return

    raise LLMRouterError("All providers failed to stream: " + " | ".join(errors))


async def _next_text_chunk(iterator: Any) -> Optional[str]:
    """Next non-empty text delta, or None at end of stream."""
    while True:
        try:
            chunk = await iterator.__anext__()
        except StopAsyncIteration:
            return None
        if chunk.choices and chunk.choices[0].delta and chunk.choices[0].delta.content:
            return chunk.choices[0].delta.content


# ----------------------------------------------------------------------------
# Phase 1B: tool calling (voice path)
# ----------------------------------------------------------------------------

_NO_TOOLS_NUDGE: Dict[str, str] = {
    "role": "system",
    "content": ("Tool calling is unavailable for this reply. Answer the caller directly in 1 to 2 short spoken "
                "Hinglish sentences. Do not mention tools, functions, JSON or internal state."),
}
_TOOL_ARTIFACT_RE = re.compile(r"<function=[^>]*>.*?(?:</function>|$)", re.DOTALL | re.IGNORECASE)


def _strip_tool_artifacts(text: str) -> str:
    """Some Llama builds print raw `<function=name>{...}</function>` into content; never speak it."""
    return _TOOL_ARTIFACT_RE.sub("", text or "").strip()


def _is_tool_use_failed(exc: BaseException) -> bool:
    """Groq returns 400 {"error": {"code": "tool_use_failed", ...}} when the model emits a malformed call."""
    if _status_of(exc) != 400:
        return False
    blob = f"{getattr(exc, 'body', '')} {exc}".lower()
    return "tool_use_failed" in blob or "failed to call a function" in blob


def _parse_tool_args(raw: str) -> Tuple[Dict[str, Any], bool]:
    """Returns (arguments, parse_error)."""
    if not raw or not raw.strip():
        return {}, False
    try:
        value = json.loads(raw)
    except (json.JSONDecodeError, ValueError):
        value = extract_json_payload(raw, expect=dict)
    if isinstance(value, dict):
        return value, False
    return {}, True


async def _tool_call_once(
    target: Target,
    messages: List[Dict[str, Any]],
    tools: Optional[List[Dict[str, Any]]],
    tool_choice: Any,
    *,
    temperature: float,
    max_tokens: int,
    timeout: float,
) -> Tuple[str, List[ToolCall]]:
    client = _get_client(target.provider)
    kwargs: Dict[str, Any] = dict(
        model=target.model, messages=messages, temperature=temperature, max_tokens=max_tokens, timeout=timeout,
    )
    if tools:
        kwargs["tools"] = tools
        kwargs["tool_choice"] = tool_choice
    if target.provider == "groq" and "gpt-oss" in target.model:
        kwargs["extra_body"] = {"reasoning_effort": "low"}
    elif target.provider == "gemini":
        kwargs["reasoning_effort"] = "none"
    try:
        resp = await asyncio.wait_for(client.chat.completions.create(**kwargs), timeout=timeout + 1.0)
    except openai.BadRequestError:
        if "extra_body" not in kwargs and "reasoning_effort" not in kwargs:
            raise
        kwargs.pop("extra_body", None)
        kwargs.pop("reasoning_effort", None)
        resp = await asyncio.wait_for(client.chat.completions.create(**kwargs), timeout=timeout + 1.0)

    msg = resp.choices[0].message if resp.choices else None
    if msg is None:
        return "", []
    # STRICT RULE: only msg.content is ever spoken. `msg.reasoning` is never read.
    text = _strip_tool_artifacts(_clean_text(msg.content or ""))

    offered = {t["function"]["name"] for t in (tools or [])}
    calls: List[ToolCall] = []
    for idx, tc in enumerate(getattr(msg, "tool_calls", None) or []):
        fn = tc.function
        raw = fn.arguments or ""
        args, bad = _parse_tool_args(raw)
        if fn.name not in offered:
            bad = True  # hallucinated tool name
        calls.append(ToolCall(id=tc.id or f"call_{idx}", name=fn.name, arguments=args,
                              raw_arguments=raw or "{}", parse_error=bad))
    return text, calls


async def _attempt_with_tools(
    target: Target,
    messages: List[Dict[str, Any]],
    tools: Optional[List[Dict[str, Any]]],
    tool_choice: Any,
    **kw: Any,
) -> Tuple[str, List[ToolCall], bool]:
    """One target: normal tool call; on `400 tool_use_failed` retry ONCE on the same model without tools."""
    empty = openai.APIConnectionError(request=httpx.Request("POST", PROVIDERS[target.provider].base_url))
    try:
        text, calls = await _tool_call_once(target, messages, tools, tool_choice, **kw)
        if not text and not calls:
            raise empty
        return text, calls, False
    except Exception as exc:  # noqa: BLE001
        if not (tools and _is_tool_use_failed(exc)):
            raise
        logger.warning("tool_use_failed on %s; retrying once without tools", target.label)

    text, _ = await _tool_call_once(target, list(messages) + [_NO_TOOLS_NUDGE], None, "none", **kw)
    if not text:
        raise empty
    return text, [], True


async def chat_with_tools(
    messages: List[Dict[str, Any]],
    tools: Optional[List[Dict[str, Any]]] = None,
    *,
    profile: str = VOICE_REALTIME,
    tool_choice: Any = "auto",
    temperature: float = 0.3,
    max_tokens: int = 300,
    timeout: Optional[float] = None,
) -> ToolChatResult:
    """Tool-calling chat on fast non-reasoning models. Never raises for a malformed tool call:
    `tool_use_failed` is recovered (no-tools retry on the same model), then provider failover."""
    if profile not in TOOL_CHAINS:
        raise ValueError(f"No tool-calling chain for profile {profile!r}")
    base_chain = TOOL_CHAINS[profile] if tools else (VOICE_FAST_TEXT_CHAIN if profile == VOICE_REALTIME else TOOL_CHAINS[profile])
    chain = _filter_chain(base_chain)
    if not chain:
        raise LLMRouterError("No LLM provider configured (set GROQ_API_KEY or GEMINI_API_KEY).")
    eff_timeout = timeout if timeout is not None else DEFAULT_TIMEOUTS[profile]

    errors: List[str] = []
    for attempt, target in enumerate(chain, start=1):
        started = time.monotonic()
        try:
            text, calls, recovered = await _attempt_with_tools(
                target, messages, tools, tool_choice,
                temperature=temperature, max_tokens=max_tokens, timeout=eff_timeout,
            )
            latency = int((time.monotonic() - started) * 1000)
            logger.info("llm tools ok %s in %dms (attempt %d, calls=%d, recovered=%s)",
                        target.label, latency, attempt, len(calls), recovered)
            return ToolChatResult(text=text, tool_calls=calls, provider=target.provider, model=target.model,
                                  latency_ms=latency, attempts=attempt, recovered=recovered)
        except Exception as exc:  # noqa: BLE001
            errors.append(f"{target.label}: {type(exc).__name__}: {str(exc)[:160]}")
            if not _should_failover(exc):
                raise LLMRouterError(f"Non-retryable error on {target.label}: {exc}") from exc
            _cooldown_until[target.label] = time.monotonic() + _cooldown_seconds(exc)
            logger.warning("tool chat failover from %s: %s", target.label, type(exc).__name__)

    raise LLMRouterError("All providers failed: " + " | ".join(errors))


# ----------------------------------------------------------------------------
# JSON extraction
# ----------------------------------------------------------------------------

_FENCE_RE = re.compile(r"```(?:json|JSON)?\s*(.*?)```", re.DOTALL)
_TRAILING_COMMA_RE = re.compile(r",\s*([}\]])")
_MAX_SCAN_STARTS = 200


def _loads(candidate: str) -> Optional[Any]:
    for text in (candidate, _TRAILING_COMMA_RE.sub(r"\1", candidate)):
        try:
            return json.loads(text)
        except (json.JSONDecodeError, ValueError):
            continue
    return None


def _matches(value: Any, expect: Optional[type]) -> bool:
    if not isinstance(value, (dict, list)):
        return False
    return expect is None or isinstance(value, expect)


def extract_json_payload(raw: str, expect: Optional[type] = dict) -> Optional[JSONPayload]:
    """
    Pull one JSON object/array out of messy LLM output: <think> blocks, markdown fences,
    preamble/epilogue text, smart quotes and trailing commas. Never raises; returns None on failure.
    `expect` = dict | list | None (accept either).
    """
    if not raw or not raw.strip():
        return None

    text = _clean_text(raw).replace("\u201c", '"').replace("\u201d", '"')
    candidates: List[str] = [m.strip() for m in _FENCE_RE.findall(text) if m.strip()]
    candidates.append(text)

    decoder = json.JSONDecoder()
    for cand in candidates:
        whole = _loads(cand)
        if _matches(whole, expect):
            return whole

        scanned = 0
        for idx, ch in enumerate(cand):
            if ch not in "{[":
                continue
            scanned += 1
            if scanned > _MAX_SCAN_STARTS:
                break
            try:
                value, _ = decoder.raw_decode(cand[idx:])
            except json.JSONDecodeError:
                continue
            if _matches(value, expect):
                return value

        # Last resort: slice first opener .. last closer and repair trailing commas.
        for opener, closer in (("{", "}"), ("[", "]")):
            start, end = cand.find(opener), cand.rfind(closer)
            if start != -1 and end > start:
                value = _loads(cand[start:end + 1])
                if _matches(value, expect):
                    return value
    return None
