import asyncio
from unittest.mock import patch

from backend.services import voice_io


def test_edge_semaphore_init():
    sem = voice_io._get_edge_semaphore()
    assert sem._value == 2
    assert voice_io.EDGE_ATTEMPT_TIMEOUT_S == 6.0


def test_strict_indian_voice_gtts_fallback(monkeypatch):
    monkeypatch.setattr(voice_io, "STRICT_INDIAN_VOICE", True)
    monkeypatch.setattr(voice_io, "_TTS_CACHE", {})

    async def _test():
        # Mock Edge-TTS to fail
        async def mock_edge_fail(*args, **kwargs):
            raise voice_io.VoiceServiceError("Edge-TTS connection throttled")

        # Mock gTTS to succeed
        async def mock_gtts_success(text):
            return b"ID3FakeIndianMP3AudioBytes", 120

        with patch.object(voice_io, "synthesize_speech_edge_tts", side_effect=mock_edge_fail), \
             patch.object(voice_io, "synthesize_speech_gtts", side_effect=mock_gtts_success):
            audio, lat, provider = await voice_io.synthesize_speech("Namaste Rohan ji, booking confirm kar di hai.")
            assert provider == "gtts"
            assert audio == b"ID3FakeIndianMP3AudioBytes"
            assert lat == 120

    asyncio.run(_test())


def test_llm_router_fast_non_reasoning_voice_chains(monkeypatch):
    from types import SimpleNamespace
    from backend.services import llm_router

    assert llm_router.VOICE_TOOL_CHAIN[0] == llm_router.GROQ_20B
    assert llm_router.VOICE_FAST_TEXT_CHAIN[0] == llm_router.GROQ_20B
    assert llm_router.PROFILE_CHAINS[llm_router.VOICE_REALTIME][0] == llm_router.GROQ_20B

    captured = {}

    async def fake_create(**kwargs):
        captured.update(kwargs)
        msg = SimpleNamespace(content="Ji bilkul, 2 plate add kar diya.", tool_calls=None)
        return SimpleNamespace(choices=[SimpleNamespace(message=msg)])

    monkeypatch.setattr(llm_router, "_is_configured", lambda p: True)
    llm_router._cooldown_until.clear()
    stub = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=fake_create)))
    monkeypatch.setattr(llm_router, "_get_client", lambda p: stub)

    res = asyncio.run(llm_router.chat_with_tools([{"role": "user", "content": "hi"}], []))
    assert res.text == "Ji bilkul, 2 plate add kar diya."
    assert captured.get("extra_body") == {"reasoning_effort": "low"}


def test_context_memory_ram_first_and_timeout_fail_open():
    from backend.services.context_memory import ContextWindowManager

    class _SlowRedis:
        def __init__(self):
            self.reads = 0

        async def read(self, sid, ttl):
            self.reads += 1
            await asyncio.sleep(5.0)  # longer than 1.5s cap
            return [], ""

        async def append_turn(self, *a):
            await asyncio.sleep(5.0)
            return []

        async def close(self):
            pass

    async def _go():
        mgr = ContextWindowManager()
        slow = _SlowRedis()
        mgr._redis = slow
        # Turn 1 write updates RAM immediately and times out fail-open on Redis in <=1.5s
        await mgr.add_turn("s1", "user", "Mutton Biryani chahiye")
        # Turn 2 read must hit RAM in 0ms without calling slow Redis at all!
        ctx = await mgr.get_context("s1")
        assert slow.reads == 0
        assert len(ctx["recent_turns"]) == 1
        assert ctx["recent_turns"][0]["content"] == "Mutton Biryani chahiye"

    asyncio.run(_go())
