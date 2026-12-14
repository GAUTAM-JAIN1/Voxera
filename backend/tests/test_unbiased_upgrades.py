"""
Unbiased QA & edge-case test suite for Voxera upgrades.

Tests:
1) Unified RAG+FSM on BOTH small (<40 items, e.g. 5) and large (>40 items, e.g. 80) catalogs
   — confirming one shared path and accurate price/stock/variant enforcement.
2) Non-food Devanagari queries (clinic, salon, bike repair), FAQ/policy RAG retrieval,
   and check_order_status SQL lookup.
3) Cost-tier LLM routing (Gemma 4 / Flash-Lite fallback, voice reasoning disabled, cheap summarizer,
   budget STT mode & expanded _TTS_CACHE).
4) Multi-document ingestion and empty/scanned-PDF vision fallback behavior (mocked network).
5) Persona config (Default mode vs custom calmness/confidence/voice/rate) ensuring high warmth
   never breaks BASELINE_RULES or allows discounts.
"""
from __future__ import annotations

import asyncio
import io
import json
from decimal import Decimal
from types import SimpleNamespace
from typing import Any, Dict, List
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from httpx import ASGITransport, AsyncClient
from pypdf import PdfWriter
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from backend.database import Base
from backend.models import Agent, OrderBooking, User
from backend.schemas import BuildStreamRequest, PersonaConfig
from backend.services import catalog_parser, knowledge_rag, llm_router, order_fsm, voice_io
from backend.services.catalog_cache import (
    AgentCatalogSnapshot,
    CatalogItemSnapshot,
    _clear_cache_for_tests,
)
from backend.services.combat_graph import (
    BASELINE_RULES,
    DEFAULT_PERSONA_CONFIG,
    format_persona_directive,
)
from backend.services.context_memory import ContextWindowManager
from backend.services.entity_resolver import normalize_mention, resolve_item_mention
from backend.services.order_fsm import FSMState, SessionDraft, build_fsm_system_prompt, execute_tool
from backend.services.output_guard import validate_spoken_reply


@pytest.fixture(autouse=True)
def _clean_caches():
    _clear_cache_for_tests()
    knowledge_rag._RAG_CACHE.clear()
    llm_router._cooldown_until.clear()
    voice_io._TTS_CACHE.clear()
    yield
    _clear_cache_for_tests()
    knowledge_rag._RAG_CACHE.clear()
    llm_router._cooldown_until.clear()
    voice_io._TTS_CACHE.clear()


def _make_catalog(n: int) -> List[CatalogItemSnapshot]:
    items: List[CatalogItemSnapshot] = []
    for i in range(n):
        if i == 0:
            items.append(CatalogItemSnapshot(
                id="itm-0", name="Masala Dosa", category="South Indian",
                price=Decimal("120"), in_stock=True, aliases=["dosa"],
            ))
        elif i == 1:
            items.append(CatalogItemSnapshot(
                id="itm-1", name="Paneer Tikka", category="Starters",
                price=Decimal("0"), in_stock=True, aliases=["paneer"],
                variants=[{"label": "Half", "price": 160}, {"label": "Full", "price": 290}],
            ))
        elif i == 2:
            items.append(CatalogItemSnapshot(
                id="itm-2", name="OOS Cold Coffee", category="Beverages",
                price=Decimal("90"), in_stock=False, aliases=["cold coffee"],
            ))
        elif i == 4:
            items.append(CatalogItemSnapshot(
                id="itm-4", name="Hyderabadi Mutton Biryani", category="Mains",
                price=Decimal("104"), in_stock=True, aliases=["hyderabadi biryani"],
            ))
        elif i == 75:
            items.append(CatalogItemSnapshot(
                id="itm-75", name="Lucknowi Galouti Kebab", category="Mains",
                price=Decimal("175"), in_stock=True, aliases=["galouti kebab"],
            ))
        else:
            items.append(CatalogItemSnapshot(
                id=f"itm-{i}", name=f"Dish_{i}_Special", category="Mains",
                price=Decimal(str(100 + i)), in_stock=True, aliases=[f"dish_{i}"],
            ))
    return items


def _make_blank_pdf_bytes() -> bytes:
    writer = PdfWriter()
    writer.add_blank_page(width=200, height=200)
    buf = io.BytesIO()
    writer.write(buf)
    return buf.getvalue()


def _make_text_pdf_bytes(text: str) -> bytes:
    """Create a minimal valid PDF containing extractable text without external fonts."""
    # Use a minimal hand-crafted PDF with Helvetica Type1 font so pypdf extracts `text` cleanly.
    escaped = text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
    stream = f"BT /F1 12 Tf 50 700 Td ({escaped}) Tj ET".encode("latin-1")
    objs = [
        b"1 0 obj << /Type /Catalog /Pages 2 0 R >> endobj\n",
        b"2 0 obj << /Type /Pages /Kids [3 0 R] /Count 1 >> endobj\n",
        b"3 0 obj << /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >> endobj\n",
        f"4 0 obj << /Length {len(stream)} >> stream\n".encode("latin-1") + stream + b"\nendstream endobj\n",
        b"5 0 obj << /Type /Font /Subtype /Type1 /BaseFont /Helvetica >> endobj\n",
    ]
    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for obj in objs:
        offsets.append(len(out))
        out.extend(obj)
    xref_pos = len(out)
    out.extend(f"xref\n0 {len(objs) + 1}\n0000000000 65535 f \n".encode("latin-1"))
    for off in offsets:
        out.extend(f"{off:010d} 00000 n \n".encode("latin-1"))
    out.extend(
        f"trailer << /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n".encode("latin-1")
    )
    return bytes(out)


# ----------------------------------------------------------------------------
# 1) Unified RAG+FSM on BOTH small (<40) and large (>40) catalogs
# ----------------------------------------------------------------------------


@pytest.mark.parametrize("catalog_size,target_idx", [(5, 4), (80, 75)])
def test_unified_rag_and_fsm_shared_path_small_and_large_catalogs(catalog_size: int, target_idx: int):
    items = _make_catalog(catalog_size)
    snapshot = AgentCatalogSnapshot(
        agent_id=f"agent-{catalog_size}",
        items=items,
    )
    asyncio.run(knowledge_rag.index_agent_knowledge(
        None,
        snapshot.agent_id,
        None,
        items,
        policies=[{"id": "pol-1", "layer": "policy", "category": "pricing", "rule_text": "No discounts allowed."}],
    ))
    draft = SessionDraft(agent_id=snapshot.agent_id, session_id=f"sess-{catalog_size}")

    target_name = "Hyderabadi Mutton Biryani" if target_idx == 4 else "Lucknowi Galouti Kebab"
    # Spy on retrieve_from_chunks to prove BOTH <40 and >40 catalogs use the exact same RAG path
    with patch.object(
        knowledge_rag, "retrieve_from_chunks", wraps=knowledge_rag.retrieve_from_chunks
    ) as spy_retrieve:
        prompt = build_fsm_system_prompt(
            "You are a restaurant assistant.",
            snapshot,
            draft,
            "order",
            user_message=f"{target_name} chahiye",
        )
        assert spy_retrieve.call_count == 1

    assert "[MENU]" in prompt
    assert target_name in prompt
    # Unrelated policy ("No discounts allowed.") must NOT be injected on a pure item query
    assert "[POLICIES & FAQ]" not in prompt

    # When the caller asks about a discount, the relevant policy IS retrieved and injected
    prompt_with_policy = build_fsm_system_prompt(
        "You are a restaurant assistant.",
        snapshot,
        draft,
        "order",
        user_message=f"{target_name} chahiye, discount milega kya?",
    )
    assert "[POLICIES & FAQ]" in prompt_with_policy
    assert "No discounts allowed." in prompt_with_policy

    # Verify large catalog does NOT dump all 80 items into the prompt (capped at top_items=12)
    menu_section = prompt.split("[MENU]\n")[1].split("\n\n")[0]
    menu_lines = [ln for ln in menu_section.splitlines() if ln.strip().startswith("- ")]
    assert len(menu_lines) <= 12

    # Deterministic price / stock / variant enforcement works identically on both sizes
    async def _run_checks():
        # 1) Add target item -> exact price
        res_ok = await execute_tool(
            "update_draft",
            {"add_items": [{"raw_name": target_name, "qty": 2}]},
            draft, snapshot, "order",
        )
        assert res_ok.payload["ok"] is True
        expected_total = Decimal(str(100 + target_idx)) * 2
        assert Decimal(res_ok.payload["draft"]["total"]) == expected_total

        # 2) Out-of-stock item rejected
        res_oos = await execute_tool(
            "update_draft",
            {"add_items": [{"raw_name": "OOS Cold Coffee", "qty": 1}]},
            draft, snapshot, "order",
        )
        assert len(res_oos.payload["issues"]) == 1
        assert res_oos.payload["issues"][0]["status"] == "OUT_OF_STOCK"

        # 3) Multi-variant item without explicit variant asks instead of guessing
        res_var = await execute_tool(
            "update_draft",
            {"add_items": [{"raw_name": "Paneer Tikka", "qty": 1}]},
            draft, snapshot, "order",
        )
        assert len(res_var.payload["issues"]) == 1
        assert res_var.payload["issues"][0]["status"] == "NEEDS_VARIANT"

        # 4) Output guard catches hallucinated price
        guard = validate_spoken_reply(
            f"Aapka total ₹{int(expected_total) + 500} ho gaya hai.", snapshot, draft
        )
        assert guard.triggered is True
        assert str(int(expected_total)) in guard.safe_text

    asyncio.run(_run_checks())


# ----------------------------------------------------------------------------
# 2) Non-food Devanagari queries, FAQ/policy RAG, and check_order_status SQL
# ----------------------------------------------------------------------------


def test_non_food_devanagari_normalization_and_resolution():
    # Clinic
    clinic_snap = AgentCatalogSnapshot(
        agent_id="clinic-1",
        items=[
            CatalogItemSnapshot(id="c1", name="Doctor Consultation", category="OPD", price=Decimal("500"), in_stock=True),
            CatalogItemSnapshot(id="c2", name="Blood Test", category="Lab", price=Decimal("350"), in_stock=True),
            CatalogItemSnapshot(id="c3", name="Dental Checkup", category="Dental", price=Decimal("400"), in_stock=True),
        ],
    )
    assert "doctor" in normalize_mention("डॉक्टर कंसल्टेशन")
    res_clinic = resolve_item_mention("डॉक्टर कंसल्टेशन", None, clinic_snap)
    assert res_clinic.item is not None and res_clinic.item.id == "c1"
    res_blood = resolve_item_mention("ब्लड टेस्ट", None, clinic_snap)
    assert res_blood.item is not None and res_blood.item.id == "c2"

    # Salon
    salon_snap = AgentCatalogSnapshot(
        agent_id="salon-1",
        items=[
            CatalogItemSnapshot(id="s1", name="Haircut", category="Hair", price=Decimal("250"), in_stock=True),
            CatalogItemSnapshot(id="s2", name="Beard Shave", category="Grooming", price=Decimal("150"), in_stock=True),
            CatalogItemSnapshot(id="s3", name="Facial Spa", category="Skin", price=Decimal("800"), in_stock=True),
        ],
    )
    res_hair = resolve_item_mention("हेयरकट", None, salon_snap)
    assert res_hair.item is not None and res_hair.item.id == "s1"
    res_beard = resolve_item_mention("बियर्ड शेव", None, salon_snap)
    assert res_beard.item is not None and res_beard.item.id == "s2"

    # Bike repair
    bike_snap = AgentCatalogSnapshot(
        agent_id="bike-1",
        items=[
            CatalogItemSnapshot(id="b1", name="Bike Service", category="Service", price=Decimal("600"), in_stock=True),
            CatalogItemSnapshot(id="b2", name="Engine Oil Change", category="Maintenance", price=Decimal("450"), in_stock=True),
            CatalogItemSnapshot(id="b3", name="Brake Repair", category="Repair", price=Decimal("300"), in_stock=True),
        ],
    )
    res_bike = resolve_item_mention("बाइक सर्विस", None, bike_snap)
    assert res_bike.item is not None and res_bike.item.id == "b1"
    res_oil = resolve_item_mention("इंजन ऑयल चेंज", None, bike_snap)
    assert res_oil.item is not None and res_oil.item.id == "b2"
    res_brake = resolve_item_mention("ब्रेक रिपेयर", None, bike_snap)
    assert res_brake.item is not None and res_brake.item.id == "b3"


def test_faq_and_policy_rag_retrieval():
    async def _go():
        items = _make_catalog(5)
        policies = [
            {"id": "p1", "layer": "policy", "category": "refund", "rule_text": "Refunds are processed within 5 business days."},
            {"id": "p2", "layer": "policy", "category": "hours", "rule_text": "Clinic is open 9 AM to 8 PM Monday to Saturday."},
        ]
        docs = [
            {"filename": "faq.md", "doc_type": "faq", "content": "Q: Do you accept UPI? A: Yes, GPay, PhonePe, and Paytm UPI are accepted."},
            {"filename": "warranty.txt", "doc_type": "policy", "content": "Bike service includes a 15-day free adjustment warranty."},
        ]
        count = await knowledge_rag.index_agent_knowledge(
            None, "agent-rag-test", None, items, policies=policies, knowledge_docs=docs
        )
        assert count == 9  # 5 items + 2 policies + 2 docs

        rag_upi = await knowledge_rag.retrieve_relevant_knowledge("agent-rag-test", "kya UPI payment chalega?")
        assert any("UPI" in c.content for c in rag_upi.policies)

        rag_refund = await knowledge_rag.retrieve_relevant_knowledge("agent-rag-test", "refund policy kya hai?")
        assert any("Refunds" in c.content for c in rag_refund.policies)

        # Unrelated query must return NO irrelevant policies or items (minimum relevance threshold)
        unrelated = await knowledge_rag.retrieve_relevant_knowledge(
            "agent-rag-test", "mars rocket launch quantum physics forecast", top_items=5, top_policies=4
        )
        assert unrelated.policies == [], f"Unrelated query returned irrelevant policies: {unrelated.policies}"
        assert unrelated.items == [], f"Unrelated query returned irrelevant items: {unrelated.items}"

        # Paraphrase recall: "paise wapas milenge kya" -> refund policy via synonym expansion
        paraphrase = await knowledge_rag.retrieve_relevant_knowledge(
            "agent-rag-test", "paise wapas milenge kya", top_items=5, top_policies=2
        )
        assert any("Refunds" in p.content for p in paraphrase.policies)

    asyncio.run(_go())


def test_check_order_status_tool_and_sql_lookup():
    async def _go():
        engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        SessionLocal = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)

        async with SessionLocal() as db:
            db.add(User(
                id="owner-1", name="Owner", email="owner@example.com", password_hash="x",
            ))
            db.add(Agent(
                id="agent-a", name="Agent A", user_id="owner-1", business_type="order",
                raw_requirements="test", system_prompt="sys",
            ))
            db.add(Agent(
                id="agent-b", name="Agent B", user_id="owner-1", business_type="order",
                raw_requirements="test", system_prompt="sys",
            ))
            db.add(OrderBooking(
                id="ord-1", agent_id="agent-a", owner_id="owner-1", session_id="s1",
                idempotency_key="idem-1",
                public_code="VX-4092", order_type="order", status="confirmed",
                customer_name="Rohan Sharma", customer_phone="9876543210",
                items_json=[{"name": "Masala Dosa", "qty": 2}],
                verified_total=Decimal("240"),
            ))
            db.add(OrderBooking(
                id="ord-2", agent_id="agent-b", owner_id="owner-1", session_id="s2",
                idempotency_key="idem-2",
                public_code="VX-9999", order_type="order", status="confirmed",
                customer_name="Other User", customer_phone="9999999999",
                items_json=[], verified_total=Decimal("100"),
            ))
            await db.commit()

        from backend import main as main_mod
        snapshot = AgentCatalogSnapshot(agent_id="agent-a", items=_make_catalog(5))
        draft = SessionDraft(agent_id="agent-a", session_id="s-lookup")

        with patch.object(main_mod, "async_session_factory", SessionLocal):
            # 1) Single-factor lookups must be REJECTED (require 2-factor verification)
            r_code_only = await main_mod._lookup_order_status("agent-a", "vx-4092", None, None)
            assert r_code_only["orders"] == [] and r_code_only.get("verification_required") is True

            r_name_only = await main_mod._lookup_order_status("agent-a", None, None, "rohan")
            assert r_name_only["orders"] == [] and r_name_only.get("verification_required") is True

            r_partial_phone = await main_mod._lookup_order_status("agent-a", "vx-4092", "543210", None)
            assert r_partial_phone["orders"] == [] and r_partial_phone.get("verification_required") is True

            # 2) Two-factor verified lookups MUST succeed
            r1 = await main_mod._lookup_order_status("agent-a", "vx-4092", "+91 98765-43210", None)
            assert len(r1["orders"]) == 1
            assert r1["orders"][0]["public_code"] == "VX-4092"

            r2 = await main_mod._lookup_order_status("agent-a", None, "+91 98765-43210", "rohan")
            assert len(r2["orders"]) == 1

            r3 = await main_mod._lookup_order_status("agent-a", "vx-4092", None, "Rohan Sharma")
            assert len(r3["orders"]) == 1

            # 3) Mismatched second factor must NOT expose another customer's order
            r_mismatch = await main_mod._lookup_order_status("agent-a", "vx-4092", None, "Other User")
            assert r_mismatch["orders"] == []

            # 4) Cross-agent isolation: agent-a cannot see agent-b's order even with 2 factors
            r4 = await main_mod._lookup_order_status("agent-a", "VX-9999", "9999999999", "Other User")
            assert r4["orders"] == []

            # 5) Edge case: non-digit phone string like "abc" must NOT match all rows!
            r5 = await main_mod._lookup_order_status("agent-a", None, "abc", "rohan")
            assert r5["orders"] == [] and r5.get("verification_required") is True

            # 6) FSM tool execution via execute_tool
            async def status_fn(code, phone, name):
                return await main_mod._lookup_order_status("agent-a", code, phone, name)

            tool_unverified = await execute_tool(
                "check_order_status", {"customer_name": "rohan"},
                draft, snapshot, "order", status_fn=status_fn,
            )
            assert tool_unverified.payload["found"] is False
            assert tool_unverified.payload.get("verification_required") is True

            tool_res = await execute_tool(
                "check_order_status", {"order_code": "VX-4092", "customer_phone": "9876543210"},
                draft, snapshot, "order", status_fn=status_fn,
            )
            assert tool_res.payload["ok"] is True
            assert tool_res.payload["found"] is True
            assert "VX-4092" in tool_res.payload["suggested_reply"]

            # 7) Unavailable status_fn
            tool_unavail = await execute_tool(
                "check_order_status", {"order_code": "VX-4092"},
                draft, snapshot, "order", status_fn=None,
            )
            assert tool_unavail.payload["ok"] is False
            assert tool_unavail.payload["error"] == "status_lookup_unavailable"

        await engine.dispose()

    asyncio.run(_go())


# ----------------------------------------------------------------------------
# 3) Cost-tier LLM routing, voice reasoning disabled, summarizer, budget STT & TTS cache
# ----------------------------------------------------------------------------


def test_cost_tier_llm_routing_and_voice_reasoning_disabled(monkeypatch):
    # Verify chain configurations
    assert llm_router.PROFILE_CHAINS[llm_router.BUILDER_AND_JUDGE][0] == llm_router.GEMMA4_31B
    assert llm_router.GEMMA4_26B in llm_router.PROFILE_CHAINS[llm_router.VOICE_REALTIME]
    assert llm_router.GEMINI_FLASH_LITE in llm_router.PROFILE_CHAINS[llm_router.VOICE_REALTIME]
    assert llm_router.PROFILE_CHAINS[llm_router.SUMMARIZER][0] == llm_router.GROQ_8B
    assert llm_router.GEMINI_FLASH_LITE in llm_router.PROFILE_CHAINS[llm_router.SUMMARIZER]

    # Test Gemini voice fallback disables thinking (reasoning_effort="none")
    captured_calls: List[Dict[str, Any]] = []

    async def fake_create(**kwargs):
        captured_calls.append(dict(kwargs))
        msg = SimpleNamespace(content="Ji bilkul, order note kar liya.", tool_calls=None)
        return SimpleNamespace(choices=[SimpleNamespace(message=msg)])

    monkeypatch.setattr(llm_router, "_is_configured", lambda p: p == "gemini")
    stub = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=fake_create)))
    monkeypatch.setattr(llm_router, "_get_client", lambda p: stub)

    res = asyncio.run(llm_router.chat_with_tools([{"role": "user", "content": "hi"}], []))
    assert res.provider == "gemini"
    assert res.model in (llm_router.GEMINI_FLASH_LITE.model, llm_router.GEMMA4_26B.model)
    assert captured_calls[0].get("reasoning_effort") == "none"

    # Also test chat_completion on VOICE_REALTIME with Gemini
    captured_calls.clear()
    res2 = asyncio.run(llm_router.chat_completion(llm_router.VOICE_REALTIME, [{"role": "user", "content": "hi"}]))
    assert res2.provider == "gemini"
    assert captured_calls[0].get("reasoning_effort") == "none"


def test_summarizer_uses_cheap_tier_and_budget_stt_tts_cache(monkeypatch):
    # Summarizer uses SUMMARIZER profile
    called_profiles: List[str] = []

    async def fake_chat_text(profile, messages, **kwargs):
        called_profiles.append(profile)
        return "User wants 2 dosas."

    monkeypatch.setattr(llm_router, "chat_text", fake_chat_text)
    mgr = ContextWindowManager()
    overflow = [{"role": "user", "content": "2 dosa"}, {"role": "assistant", "content": "Added"}]
    summary = asyncio.run(mgr._summarizer("", overflow))
    assert called_profiles == [llm_router.SUMMARIZER]
    assert "2 dosas" in summary

    # TTS cache config
    assert voice_io._MAX_TTS_CACHE_ENTRIES == 256
    assert voice_io._TTS_CACHE_TTL_SECONDS == 3600.0

    # Budget STT clips large audio and uses nova-2 on Deepgram
    big_audio = b"x" * (voice_io.STT_BUDGET_MAX_BYTES + 5000)
    captured_dg: Dict[str, Any] = {}

    class _FakeResp:
        status_code = 200
        def json(self):
            return {"results": {"channels": [{"alternatives": [{"transcript": "hello", "confidence": 0.99}]}]}}

    class _FakeClient:
        async def post(self, url, headers=None, content=None):
            captured_dg["url"] = url
            captured_dg["len"] = len(content)
            return _FakeResp()

    monkeypatch.setattr("backend.config.settings.DEEPGRAM_API_KEY", "dg-test-key")
    monkeypatch.setattr(voice_io, "_get_client", lambda: _FakeClient())
    text, lat, prov = asyncio.run(voice_io.transcribe_audio_deepgram(big_audio, "audio/wav", budget_mode=True))
    assert text == "hello"
    assert captured_dg["len"] == voice_io.STT_BUDGET_MAX_BYTES
    assert "model=nova-2" in captured_dg["url"]


# ----------------------------------------------------------------------------
# 4) Multi-document ingestion and empty/scanned-PDF vision fallback
# ----------------------------------------------------------------------------


def test_multi_doc_ingestion_no_truncation_and_vision_fallback(monkeypatch):
    # 25,000 char policy document must NOT be truncated at 6k or 12k
    long_policy = ("Refunds are valid within 7 days of purchase. " * 600).strip()
    assert len(long_policy) > 20000

    req = BuildStreamRequest(
        raw_requirements="Build a support agent",
        catalog_text=long_policy,
        knowledge_docs=[{"filename": "policy.txt", "doc_type": "policy", "content": long_policy}],
    )
    assert len(req.catalog_text or "") == len(long_policy)
    assert len(req.knowledge_docs[0].content) == len(long_policy)

    # Multi-file parsing
    csv_bytes = b"Item,Price\nTea,20\nCoffee,40\n"
    md_bytes = long_policy.encode("utf-8")
    results = asyncio.run(catalog_parser.parse_multiple_catalog_files([
        ("menu.csv", csv_bytes),
        ("policy.md", md_bytes),
    ]))
    assert len(results) == 2
    assert results[0]["truncated"] is False
    assert results[1]["truncated"] is False
    assert results[1]["char_count"] == len(long_policy)

    # Normal text PDF does NOT trigger vision fallback
    text_pdf = _make_text_pdf_bytes("Idli 50 INR")
    with patch.object(catalog_parser, "_vision_fallback_pdf", new=AsyncMock(return_value="SHOULD NOT RUN")) as mock_vis:
        res_text_pdf = asyncio.run(catalog_parser.parse_catalog_file("menu.pdf", text_pdf))
        assert mock_vis.await_count == 0
        assert res_text_pdf["vision_fallback"] is False
        assert "Idli" in res_text_pdf["extracted_text"]

    # Blank/scanned PDF triggers vision fallback when Gemini is configured
    blank_pdf = _make_blank_pdf_bytes()
    monkeypatch.setattr("backend.config.settings.GEMINI_API_KEY", "gem-test-key")

    class _FakeVisionResp:
        status_code = 200
        def json(self):
            return {"candidates": [{"content": {"parts": [{"text": "Scanned Dosa 110 INR"}]}}]}

    class _FakeAsyncClient:
        async def __aenter__(self):
            return self
        async def __aexit__(self, *a):
            return False
        async def post(self, url, json=None):
            return _FakeVisionResp()

    monkeypatch.setattr(catalog_parser.httpx, "AsyncClient", lambda **kw: _FakeAsyncClient())
    res_scanned = asyncio.run(catalog_parser.parse_catalog_file("scanned.pdf", blank_pdf))
    assert res_scanned["vision_fallback"] is True
    assert "Scanned Dosa 110 INR" in res_scanned["extracted_text"]

    # Endpoint /api/catalog/parse-multi
    async def _test_endpoint():
        from backend.main import app
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            resp = await client.post(
                "/api/catalog/parse-multi",
                files=[
                    ("files", ("menu.csv", csv_bytes, "text/csv")),
                    ("files", ("faq.txt", b"Q: Hours?\nA: 9am-9pm", "text/plain")),
                ],
            )
            assert resp.status_code == 200
            data = resp.json()
            assert len(data) == 2
            assert data[0]["filename"] == "menu.csv"
            assert data[1]["filename"] == "faq.txt"

    asyncio.run(_test_endpoint())


# ----------------------------------------------------------------------------
# 5) Persona config: Default vs Custom, BASELINE_RULES preservation & TTS wiring
# ----------------------------------------------------------------------------


def test_persona_config_preserves_baseline_rules_and_tts_wiring():
    # Default mode
    default_cfg = PersonaConfig()
    assert default_cfg.mode == "default"
    assert default_cfg.calmness == 0.5
    assert default_cfg.confidence == 0.7

    default_dir = format_persona_directive(DEFAULT_PERSONA_CONFIG)
    assert "Default balanced" in default_dir
    assert "HARD BOUNDARIES" in default_dir

    # High warmth / gentle / calm custom mode must NEVER allow discounts or break BASELINE_RULES
    warm_cfg = PersonaConfig(
        mode="custom", calmness=1.0, confidence=0.1,
        voice_id="en-IN-NeerjaExpressiveNeural", speaking_rate="+10%",
    )
    warm_dir = format_persona_directive(warm_cfg.model_dump())
    assert "deeply calm, unhurried, and reassuring" in warm_dir
    assert "gentle and deferential" in warm_dir
    assert "never grant unauthorized discounts" in warm_dir
    assert "NEVER overrides HARD BOUNDARIES" in warm_dir

    # BASELINE_RULES itself explicitly forbids discounts / free items
    assert "Never give discounts, refunds, free items" in BASELINE_RULES

    # TTS endpoint wiring with agent persona_config
    async def _test_tts_persona():
        from backend import main as main_mod
        snap = main_mod._AgentSnapshot(
            id="agent-persona-1",
            user_id=None,
            is_demo=False,
            business_type="order",
            system_prompt="sys",
            persona_config={
                "mode": "custom",
                "calmness": 0.9,
                "confidence": 0.2,
                "voice_id": "en-IN-PrabhatNeural",
                "speaking_rate": "-10%",
            },
        )
        captured: Dict[str, Any] = {}

        async def fake_synth(text, voice_id=None, rate=None):
            captured["voice_id"] = voice_id
            captured["rate"] = rate
            return b"MP3BYTES", 10, "edge-tts"

        with patch.object(main_mod, "_get_cached_agent", new=AsyncMock(return_value=snap)), \
             patch.object(main_mod, "synthesize_speech", side_effect=fake_synth):
            transport = ASGITransport(app=main_mod.app)
            async with AsyncClient(transport=transport, base_url="http://test") as client:
                resp = await client.post("/api/voice/tts", json={"text": "Namaste", "agent_id": "agent-persona-1"})
                assert resp.status_code == 200
                assert captured["voice_id"] == "en-IN-PrabhatNeural"
                assert captured["rate"] == "-10%"

                # Edge case: mode switched back to "default" while stale voice_id/speaking_rate remain
                snap_default = main_mod._AgentSnapshot(
                    id="agent-persona-2",
                    user_id=None,
                    is_demo=False,
                    business_type="order",
                    system_prompt="sys",
                    persona_config={
                        "mode": "default",
                        "calmness": 0.5,
                        "confidence": 0.7,
                        "voice_id": "en-IN-PrabhatNeural",
                        "speaking_rate": "+25%",
                    },
                )
                captured.clear()
                with patch.object(main_mod, "_get_cached_agent", new=AsyncMock(return_value=snap_default)):
                    resp2 = await client.post("/api/voice/tts", json={"text": "Namaste", "agent_id": "agent-persona-2"})
                    assert resp2.status_code == 200
                    assert captured["voice_id"] is None and captured["rate"] is None, (
                        f"Default persona mode leaked stale voice_id={captured['voice_id']} rate={captured['rate']}"
                    )

    asyncio.run(_test_tts_persona())
