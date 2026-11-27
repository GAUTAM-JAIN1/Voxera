"""
Regression tests for Production Bugs (P0-P2):
1. Early name/phone capture in BROWSING/COLLECTING_ITEMS states (No context amnesia).
2. Multi-action edit with fuzzy/Devanagari/Whisper item removal (e.g. 'कोक' / 'cock' / 'thanda').
3. Ambiguity resolution listing all options with variants/prices.
4. Voice reply sentence deduplication (No stuttered/repeated sentences).
5. TTS text sanitization (Range normalization '35-45' -> '35 se 45' and slashes 'Cash/UPI' -> 'Cash ya UPI').
"""
import asyncio
from decimal import Decimal
import pytest

from backend.main import _clean_voice_reply
from backend.services.catalog_cache import AgentCatalogSnapshot, CatalogItemSnapshot
from backend.services.entity_resolver import normalize_mention
from backend.services.order_fsm import (
    FSMState,
    LineItem,
    SessionDraft,
    execute_tool,
    tools_for_state,
)
from backend.services.voice_io import sanitize_for_tts

run = asyncio.run


def _sample_snapshot() -> AgentCatalogSnapshot:
    items = [
        CatalogItemSnapshot("i-cb", "Chicken Biryani", "Main Course", Decimal("320"), True,
                            [{"label": "Half", "price": 180}, {"label": "Full", "price": 320}],
                            ["chicken biryani", "biryani"]),
        CatalogItemSnapshot("i-mb", "Mutton Biryani", "Main Course", Decimal("440"), True,
                            [{"label": "Half", "price": 240}, {"label": "Full", "price": 440}],
                            ["mutton biryani", "biryani"]),
        CatalogItemSnapshot("i-coke", "Coca-Cola", "Beverages", Decimal("40"), True, [],
                            ["coke", "coca cola", "thanda", "cold drink"]),
    ]
    return AgentCatalogSnapshot(agent_id="test-agent", items=items)


def test_set_customer_details_executable_in_browsing():
    """set_customer_details can be executed in BROWSING state without 'tool_not_available_in_state'."""
    snap = _sample_snapshot()
    draft = SessionDraft(agent_id="test-agent", session_id="test-sess")
    res = run(execute_tool("set_customer_details", {"name": "Gautam", "phone": "9350380995"}, draft, snap, "order"))
    assert res.payload["ok"] is True
    assert draft.customer_name == "Gautam"
    assert draft.customer_phone == "9350380995"


def test_customer_details_saved_early_persists_across_items():
    """Customer giving name/phone on Turn 1 in BROWSING state is remembered when items are added later."""
    snap = _sample_snapshot()
    draft = SessionDraft(agent_id="test-agent", session_id="sess-early-details")
    assert draft.state == FSMState.BROWSING

    # Turn 1: Caller says "Mera naam Gautam hai, phone 9350380995"
    res1 = run(execute_tool("set_customer_details", {"name": "Gautam", "phone": "9350380995"},
                            draft, snap, "order"))
    assert res1.payload["ok"] is True
    assert draft.customer_name == "Gautam"
    assert draft.customer_phone == "9350380995"
    assert draft.state == FSMState.BROWSING  # Still browsing because no items yet

    # Turn 2: Caller picks an item: Mutton Biryani (Full)
    res2 = run(execute_tool("update_draft", {
        "add_items": [{"raw_name": "Mutton Biryani", "variant_hint": "Full", "qty": 1}],
        "done_adding": True,
    }, draft, snap, "order"))
    assert res2.payload["ok"] is True
    assert len(draft.items) == 1
    assert draft.items[0].name == "Mutton Biryani"

    # Context memory intact: details must NOT be forgotten!
    assert draft.customer_name == "Gautam"
    assert draft.customer_phone == "9350380995"
    # Because details are already complete, state should advance directly to AWAITING_CONFIRM!
    assert draft.state == FSMState.AWAITING_CONFIRM


def test_multi_action_swap_and_fuzzy_whisper_removal():
    """
    Test turn: 'Chicken ki jagah Mutton wali kar do aur Coke hata dena'.
    Tests fuzzy removal with Whisper misspellings ('cock' / 'kok') and Devanagari script ('कोक').
    """
    snap = _sample_snapshot()
    draft = SessionDraft(agent_id="test-agent", session_id="sess-multi-action")

    # Initial cart: Chicken Biryani (₹320) + Coca-Cola (₹40) = ₹360
    draft.items.append(LineItem(item_id="i-cb", name="Chicken Biryani", qty=1, unit_price="320.00", confidence=0.95))
    draft.items.append(LineItem(item_id="i-coke", name="Coca-Cola", qty=1, unit_price="40.00", confidence=0.95))
    assert draft.verified_total == Decimal("360.00")

    # Devanagari & Whisper mention normalization test
    assert normalize_mention("कोक") == "coke"
    assert normalize_mention("cock") == "coke"
    assert normalize_mention("thanda") == "thanda"

    # Multi-action tool call: add Mutton Biryani, remove Chicken Biryani AND remove Coke (using Devanagari 'कोक')
    res = run(execute_tool("update_draft", {
        "add_items": [{"raw_name": "Mutton Biryani", "variant_hint": "Full", "qty": 1}],
        "remove_items": ["Chicken Biryani", "कोक"],
    }, draft, snap, "order"))

    assert res.payload["ok"] is True
    assert "Chicken Biryani" in res.payload["removed"]
    assert "Coca-Cola" in res.payload["removed"]
    assert len(draft.items) == 1
    assert draft.items[0].name == "Mutton Biryani"
    assert draft.verified_total == Decimal("440.00")


def test_ambiguity_resolution_lists_all_matching_options():
    """When a query like 'biryani' matches multiple items, suggested_reply must list ALL matching items."""
    snap = _sample_snapshot()
    draft = SessionDraft(agent_id="test-agent", session_id="sess-ambiguity")

    res = run(execute_tool("update_draft", {
        "add_items": [{"raw_name": "biryani", "qty": 1}],
    }, draft, snap, "order"))

    assert any(i["status"] == "AMBIGUOUS" for i in res.payload.get("issues", []))
    suggested = res.payload.get("suggested_reply", "")
    assert "Chicken Biryani" in suggested
    assert "Mutton Biryani" in suggested


def test_clean_voice_reply_sentence_deduplication():
    """Eliminates stuttered/duplicate sentence concatenations from tool loops."""
    raw = "Kripya batayein ki aapko kaun kaun se items chahiye. Sure. Batayiye ki aapko kaun kaun se items chahiye."
    cleaned = _clean_voice_reply(raw)
    # The duplicate sentence must be removed
    assert cleaned.count("items chahiye") == 1


def test_sanitize_for_tts_ranges_and_slashes():
    """Ranges like '35-45' become '35 se 45' and slashes like 'Cash/UPI' become 'Cash ya UPI'."""
    text = "Delivery 35-45 minutes mein ho jayegi. Payment Cash/UPI dono se accept hai."
    sanitized = sanitize_for_tts(text)
    assert "35 se 45" in sanitized
    assert "Cash ya UPI" in sanitized
