"""
Phase 1A deterministic test suite.

Zero LLM calls, zero network, zero real database -- every test here is pure Python /
in-memory and the whole file runs in well under a second. Run with:

    pytest backend/tests/test_phase1a_deterministic.py -v
"""
from __future__ import annotations

import time
from decimal import Decimal

import pytest

from backend.services.catalog_cache import (
    AgentCatalogSnapshot,
    CatalogItemSnapshot,
    ServiceSlotSnapshot,
    _clear_cache_for_tests,
    _seed_cache_for_tests,
    get_agent_snapshot,
    invalidate_agent,
    patch_item_stock,
)
from backend.services.catalog_extractor import (
    CatalogItemSpec,
    ExtractedCatalogSpec,
    fallback_parse_catalog,
)
from backend.services.entity_resolver import (
    DraftSummary,
    ResolutionStatus,
    compute_verified_draft,
    normalize_mention,
    resolve_item_mention,
)

# ----------------------------------------------------------------------------
# Shared fixture catalog
# ----------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _clean_cache():
    _clear_cache_for_tests()
    yield
    _clear_cache_for_tests()


@pytest.fixture
def catalog():
    return [
        CatalogItemSnapshot(
            id="itm-chicken", name="Chicken Biryani", category="Biryani", price=Decimal("280"),
            in_stock=True, aliases=["chicken briyani", "murgh biryani"],
        ),
        CatalogItemSnapshot(
            id="itm-mutton", name="Dum Awadhi Mutton Biryani", category="Biryani", price=Decimal("380"),
            in_stock=True, aliases=["mutton briyani", "mutton biryani"],
        ),
        CatalogItemSnapshot(
            id="itm-coke", name="Coca-Cola", category="Beverages", price=Decimal("40"),
            in_stock=True, aliases=["thanda", "cold drink", "coke"],
        ),
        CatalogItemSnapshot(
            id="itm-pepsi", name="Pepsi", category="Beverages", price=Decimal("40"),
            in_stock=True, aliases=["cold drink", "pepsi"],
        ),
        CatalogItemSnapshot(
            id="itm-paneer", name="Paneer Tikka", category="Starters", price=Decimal("0"),
            in_stock=False, aliases=["paneer"],
            variants=[{"label": "Half", "price": 150}, {"label": "Full", "price": 280}],
        ),
        CatalogItemSnapshot(
            id="itm-samosa", name="Samosa", category="Starters", price=Decimal("30"),
            in_stock=True, aliases=["samosa"],
        ),
    ]


@pytest.fixture
def snapshot(catalog):
    return AgentCatalogSnapshot(agent_id="agent-1", items=catalog)


# ----------------------------------------------------------------------------
# 1-3: exact / typo / colloquial-alias matches
# ----------------------------------------------------------------------------


def test_exact_name_match(snapshot):
    r = resolve_item_mention("Chicken Biryani", None, snapshot)
    assert r.status == ResolutionStatus.MATCHED
    assert r.item.id == "itm-chicken"


def test_hinglish_typo_matches_mutton_biryani(snapshot):
    r = resolve_item_mention("muton briyani", None, snapshot)
    assert r.status == ResolutionStatus.MATCHED
    assert r.item.name == "Dum Awadhi Mutton Biryani"


def test_colloquial_alias_thanda_matches_coke(snapshot):
    r = resolve_item_mention("thanda", None, snapshot)
    assert r.status == ResolutionStatus.MATCHED
    assert r.item.id == "itm-coke"


def test_sentence_with_filler_words_still_resolves(snapshot):
    r = resolve_item_mention("mujhe ek thanda dedo please", None, snapshot)
    assert r.status == ResolutionStatus.MATCHED
    assert r.item.id == "itm-coke"


# ----------------------------------------------------------------------------
# 4-5: category ambiguity
# ----------------------------------------------------------------------------


def test_shared_alias_cold_drink_is_ambiguous(snapshot):
    r = resolve_item_mention("cold drink", None, snapshot)
    assert r.status == ResolutionStatus.AMBIGUOUS
    names = {c.name for c in r.candidates}
    assert {"Coca-Cola", "Pepsi"} <= names


def test_generic_category_term_is_ambiguous():
    items = [
        CatalogItemSnapshot(id="a", name="Coca-Cola", category="Beverages", price=Decimal("40"), in_stock=True),
        CatalogItemSnapshot(id="b", name="Pepsi", category="Beverages", price=Decimal("40"), in_stock=True),
        CatalogItemSnapshot(id="c", name="Sprite", category="Beverages", price=Decimal("40"), in_stock=True),
    ]
    snap = AgentCatalogSnapshot(agent_id="agent-2", items=items)
    r = resolve_item_mention("beverages", None, snap)
    assert r.status == ResolutionStatus.AMBIGUOUS
    assert len(r.candidates) >= 2


def test_single_item_category_is_not_ambiguous():
    items = [CatalogItemSnapshot(id="a", name="Samosa", category="Starters", price=Decimal("30"), in_stock=True)]
    snap = AgentCatalogSnapshot(agent_id="agent-3", items=items)
    r = resolve_item_mention("starters", None, snap)
    assert r.status == ResolutionStatus.MATCHED


# ----------------------------------------------------------------------------
# 6-8: variant enforcement
# ----------------------------------------------------------------------------


def test_variant_missing_returns_needs_variant(snapshot):
    r = resolve_item_mention("paneer tikka", None, snapshot)
    assert r.status == ResolutionStatus.NEEDS_VARIANT
    assert r.item.id == "itm-paneer"


def test_variant_provided_resolves_correct_price(snapshot):
    # mark in stock for this test: variant path is checked before stock in the real
    # pipeline order, but we want to isolate variant selection here.
    snapshot.items[4].in_stock = True
    r = resolve_item_mention("paneer tikka", "full", snapshot)
    assert r.status == ResolutionStatus.MATCHED
    assert r.variant == {"label": "Full", "price": 280}


def test_variant_hint_half_resolves_half(snapshot):
    snapshot.items[4].in_stock = True
    r = resolve_item_mention("paneer", "half plate", snapshot)
    assert r.status == ResolutionStatus.MATCHED
    assert r.variant["label"] == "Half"


def test_unclear_variant_hint_still_needs_variant(snapshot):
    snapshot.items[4].in_stock = True
    r = resolve_item_mention("paneer tikka", "xyz123", snapshot)
    assert r.status == ResolutionStatus.NEEDS_VARIANT


# ----------------------------------------------------------------------------
# 9: close-margin disambiguation
# ----------------------------------------------------------------------------


def test_bare_biryani_is_ambiguous_between_chicken_and_mutton(snapshot):
    r = resolve_item_mention("biryani", None, snapshot)
    assert r.status == ResolutionStatus.AMBIGUOUS
    names = {c.name for c in r.candidates}
    assert "Chicken Biryani" in names and "Dum Awadhi Mutton Biryani" in names


# ----------------------------------------------------------------------------
# 10-11: out-of-stock + alternatives
# ----------------------------------------------------------------------------


def test_out_of_stock_item_with_variant_resolved_first(snapshot):
    r = resolve_item_mention("paneer tikka", "full", snapshot)
    assert r.status == ResolutionStatus.OUT_OF_STOCK
    assert r.item.id == "itm-paneer"


def test_out_of_stock_alternatives_same_category(snapshot):
    r = resolve_item_mention("paneer tikka", "full", snapshot)
    alt_names = {a.name for a in r.alternatives}
    assert "Samosa" in alt_names  # same "Starters" category, in stock


def test_out_of_stock_with_no_alternatives_returns_empty_list():
    items = [
        CatalogItemSnapshot(id="a", name="Rare Dish", category="Specials", price=Decimal("500"), in_stock=False),
    ]
    snap = AgentCatalogSnapshot(agent_id="agent-4", items=items)
    r = resolve_item_mention("rare dish", None, snap)
    assert r.status == ResolutionStatus.OUT_OF_STOCK
    assert r.alternatives == []


# ----------------------------------------------------------------------------
# 12-15: escalate-exit loop breaker
# ----------------------------------------------------------------------------


def test_escalate_exit_after_two_ambiguous_attempts(snapshot):
    r = resolve_item_mention("biryani", None, snapshot, prior_attempts=2)
    assert r.status == ResolutionStatus.ESCALATE_EXIT


def test_escalate_exit_after_two_no_match_attempts(snapshot):
    r = resolve_item_mention("zzqxpw nonsense gibberish", None, snapshot, prior_attempts=2)
    assert r.status == ResolutionStatus.ESCALATE_EXIT


def test_escalate_exit_after_two_needs_variant_attempts(snapshot):
    r = resolve_item_mention("paneer tikka", None, snapshot, prior_attempts=2)
    assert r.status == ResolutionStatus.ESCALATE_EXIT


def test_one_prior_attempt_does_not_escalate_yet(snapshot):
    r = resolve_item_mention("biryani", None, snapshot, prior_attempts=1)
    assert r.status == ResolutionStatus.AMBIGUOUS


def test_escalate_exit_does_not_apply_to_matched(snapshot):
    r = resolve_item_mention("thanda", None, snapshot, prior_attempts=5)
    assert r.status == ResolutionStatus.MATCHED


def test_escalate_exit_does_not_apply_to_out_of_stock(snapshot):
    r = resolve_item_mention("paneer tikka", "full", snapshot, prior_attempts=5)
    assert r.status == ResolutionStatus.OUT_OF_STOCK


# ----------------------------------------------------------------------------
# 16-18: no-match / empty edge cases
# ----------------------------------------------------------------------------


def test_completely_unrelated_query_is_no_match(snapshot):
    r = resolve_item_mention("quantum flux capacitor repair", None, snapshot)
    assert r.status == ResolutionStatus.NO_MATCH


def test_empty_query_is_no_match(snapshot):
    r = resolve_item_mention("", None, snapshot)
    assert r.status == ResolutionStatus.NO_MATCH


def test_empty_catalog_is_no_match():
    snap = AgentCatalogSnapshot(agent_id="agent-empty", items=[])
    r = resolve_item_mention("anything", None, snap)
    assert r.status == ResolutionStatus.NO_MATCH


# ----------------------------------------------------------------------------
# 19-22: normalization
# ----------------------------------------------------------------------------


def test_normalize_strips_filler_words():
    assert normalize_mention("mujhe thanda chahiye") == "thanda"


def test_normalize_strips_plural_s():
    assert normalize_mention("cokes") == "coke"


def test_normalize_keeps_short_words_unsingularized():
    # "gas" ends in 's' but is <=3 chars after stripping trailing s check (len>3 guard)
    assert normalize_mention("gas") == "gas"


def test_normalize_strips_punctuation():
    assert normalize_mention("chicken, biryani!!") == "chicken biryani"


def test_normalize_handles_pure_whitespace():
    assert normalize_mention("   ") == ""


# ----------------------------------------------------------------------------
# 23-27: write-through RAM cache
# ----------------------------------------------------------------------------


def test_patch_item_stock_updates_ram_immediately():
    item = CatalogItemSnapshot(id="i1", name="Coke", category="Beverages", price=Decimal("40"), in_stock=True)
    snap = AgentCatalogSnapshot(agent_id="agent-5", items=[item])
    _seed_cache_for_tests(snap)
    assert patch_item_stock("agent-5", "i1", False) is True
    assert snap.item_by_id("i1").in_stock is False


def test_patch_item_stock_toggle_back_on():
    item = CatalogItemSnapshot(id="i1", name="Coke", category="Beverages", price=Decimal("40"), in_stock=False)
    snap = AgentCatalogSnapshot(agent_id="agent-6", items=[item])
    _seed_cache_for_tests(snap)
    assert patch_item_stock("agent-6", "i1", True) is True
    assert snap.item_by_id("i1").in_stock is True


def test_patch_item_stock_missing_agent_is_noop():
    assert patch_item_stock("no-such-agent", "i1", False) is False


def test_patch_item_stock_missing_item_is_noop():
    snap = AgentCatalogSnapshot(agent_id="agent-7", items=[])
    _seed_cache_for_tests(snap)
    assert patch_item_stock("agent-7", "ghost-item", False) is False


def test_invalidate_agent_drops_cache_entry():
    item = CatalogItemSnapshot(id="i1", name="Coke", category="Beverages", price=Decimal("40"), in_stock=True)
    snap = AgentCatalogSnapshot(agent_id="agent-8", items=[item])
    _seed_cache_for_tests(snap)
    invalidate_agent("agent-8")
    assert patch_item_stock("agent-8", "i1", False) is False  # nothing cached anymore


def test_stale_snapshot_is_detected_as_expired():
    item = CatalogItemSnapshot(id="i1", name="Coke", category="Beverages", price=Decimal("40"), in_stock=True)
    snap = AgentCatalogSnapshot(agent_id="agent-9", items=[item], loaded_at=time.monotonic() - 10_000)
    from backend.services.catalog_cache import _is_fresh
    assert _is_fresh(snap) is False


# ----------------------------------------------------------------------------
# 28-33: Decimal math
# ----------------------------------------------------------------------------


def test_draft_multiple_quantities_single_item(catalog):
    draft = compute_verified_draft([{"item": catalog[2], "variant": None, "qty": 3}])  # Coca-Cola x3 @ 40
    assert draft.subtotal == Decimal("120.00")
    assert draft.total == Decimal("120.00")


def test_draft_multiple_items_with_variant(catalog):
    draft = compute_verified_draft([
        {"item": catalog[0], "variant": None, "qty": 2},  # Chicken Biryani x2 @ 280 = 560
        {"item": catalog[4], "variant": {"label": "Half", "price": 150}, "qty": 1},  # Paneer Half = 150
    ])
    assert draft.subtotal == Decimal("710.00")
    assert len(draft.lines) == 2
    assert draft.lines[1].variant_label == "Half"


def test_draft_zero_quantity_raises(catalog):
    with pytest.raises(ValueError):
        compute_verified_draft([{"item": catalog[0], "variant": None, "qty": 0}])


def test_draft_negative_quantity_raises(catalog):
    with pytest.raises(ValueError):
        compute_verified_draft([{"item": catalog[0], "variant": None, "qty": -2}])


def test_draft_non_integer_quantity_raises(catalog):
    with pytest.raises(ValueError):
        compute_verified_draft([{"item": catalog[0], "variant": None, "qty": 1.5}])


def test_draft_decimal_precision_no_float_drift():
    # Classic float trap: 0.1 + 0.2 != 0.3 in binary float. Decimal must get this exact.
    item = CatalogItemSnapshot(id="x", name="Trinket", category="Misc", price=Decimal("0.10"), in_stock=True)
    draft = compute_verified_draft([{"item": item, "variant": None, "qty": 3}])
    assert draft.subtotal == Decimal("0.30")


# ----------------------------------------------------------------------------
# 34-38: catalog_extractor deterministic fallback parser
# ----------------------------------------------------------------------------


def test_fallback_parses_dash_rs_format():
    spec = fallback_parse_catalog("Brake pad replacement - Rs. 650")
    assert len(spec.catalog_items) == 1
    assert spec.catalog_items[0].name == "Brake pad replacement"
    assert spec.catalog_items[0].price == Decimal("650")


def test_fallback_parses_colon_format():
    spec = fallback_parse_catalog("Oil change: 450")
    assert len(spec.catalog_items) == 1
    assert spec.catalog_items[0].price == Decimal("450")


def test_fallback_ignores_non_matching_lines():
    spec = fallback_parse_catalog("Welcome to our shop!\nWe are open 9 to 8.\nOil change: 450")
    assert len(spec.catalog_items) == 1
    assert spec.catalog_items[0].name == "Oil change"


def test_fallback_returns_empty_but_valid_spec_for_garbage():
    spec = fallback_parse_catalog("nothing parseable here at all")
    assert isinstance(spec, ExtractedCatalogSpec)
    assert spec.catalog_items == []


def test_catalog_item_spec_coerces_currency_symbol_price():
    item = CatalogItemSpec(name="Full Service", price="₹1,200")
    assert item.price == Decimal("1200")


def test_catalog_item_spec_dedupes_and_caps_aliases():
    item = CatalogItemSpec(
        name="Coca-Cola", price=Decimal("40"),
        aliases=["Thanda", "thanda", "Cold Drink", "cold drink", "coke", "fizzy", "soda", "pop"],
    )
    assert item.aliases == ["thanda", "cold drink", "coke", "fizzy", "soda", "pop"]
    assert len(item.aliases) == 6


def test_draft_summary_is_empty_for_empty_input():
    draft = compute_verified_draft([])
    assert draft.subtotal == Decimal("0.00")
    assert draft.lines == []
