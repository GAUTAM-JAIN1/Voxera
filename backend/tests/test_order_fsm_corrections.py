import asyncio
from decimal import Decimal

from backend.services.catalog_cache import AgentCatalogSnapshot, CatalogItemSnapshot
from backend.services.order_fsm import (
    FSMState,
    LineItem,
    SessionDraft,
    build_fsm_system_prompt,
    execute_tool,
)

run = asyncio.run


def _sattvik_snapshot() -> AgentCatalogSnapshot:
    items = [
        CatalogItemSnapshot(
            "i-sp",
            "Shahi Paneer",
            "Main Course",
            Decimal("320"),
            True,
            [{"label": "Full", "price": 320}, {"label": "Half", "price": 190}],
            ["shahi paneer", "paneer", "shahi", "shahi paneer half"],
        ),
        CatalogItemSnapshot(
            "i-chaas",
            "Masala Chaas",
            "Beverages",
            Decimal("50"),
            True,
            [],
            ["masala chaas", "chaas", "buttermilk"],
        ),
        CatalogItemSnapshot(
            "i-lassi",
            "Sweet Lassi",
            "Beverages",
            Decimal("80"),
            True,
            [],
            ["sweet lassi", "meethi lassi", "lassi"],
        ),
    ]
    return AgentCatalogSnapshot(
        agent_id="sattvik-1",
        items=items,
        allowed_prices={Decimal("320"), Decimal("190"), Decimal("50"), Decimal("80")},
    )


def test_ambiguous_multi_variant_never_defaults_to_full():
    snap = _sattvik_snapshot()
    draft = SessionDraft(agent_id="sattvik-1", session_id="s1")

    # Even if LLM guesses variant_hint="Full" when user only said "ek shahi paneer ek chaas",
    # Python strips the unmentioned variant so Shahi Paneer MUST return needs_variant=True with no ghost item.
    ex = run(
        execute_tool(
            "update_draft",
            {
                "add_items": [
                    {"raw_name": "shahi paneer", "variant_hint": "Full", "qty": 1},
                    {"raw_name": "chaas", "qty": 1},
                ]
            },
            draft,
            snap,
            "order",
            user_message="ek shahi paneer ek chaas",
        )
    )
    payload = ex.payload
    assert payload.get("needs_variant") is True
    assert payload.get("item") == "Shahi Paneer"
    assert payload.get("available_variants") == ["Full (₹320)", "Half (₹190)"]
    assert [i.name for i in draft.items] == ["Masala Chaas"]  # No ghost Shahi Paneer Full!

    # Direct set_cart_items without variant also refuses to default to Full
    draft2 = SessionDraft(agent_id="sattvik-1", session_id="s2")
    ex2 = run(
        execute_tool(
            "set_cart_items",
            {"items": [{"item_name": "Shahi Paneer", "quantity": 1}]},
            draft2,
            snap,
            "order",
            user_message="bas shahi paneer kar do",
        )
    )
    assert ex2.payload["ok"] is False
    assert ex2.payload["needs_variant"] is True
    assert ex2.payload["item"] == "Shahi Paneer"
    assert draft2.items == []


def test_replace_cart_from_full_to_half_yields_exact_190():
    snap = _sattvik_snapshot()
    draft = SessionDraft(
        agent_id="sattvik-1",
        session_id="s3",
        state=FSMState.COLLECTING_ITEMS,
        items=[LineItem("i-sp", "Shahi Paneer", 1, "320.00", variant_label="Full")],
    )
    assert draft.verified_total == Decimal("320.00")

    # Replacing 1 Full with 1 Half via set_cart_items must NOT stack (no 510, no 380)
    ex = run(
        execute_tool(
            "set_cart_items",
            {"items": [{"item_name": "Shahi Paneer", "variant": "Half", "quantity": 1}]},
            draft,
            snap,
            "order",
            user_message="nahi bas half",
        )
    )
    assert ex.payload["ok"] is True
    assert len(draft.items) == 1
    assert draft.items[0].name == "Shahi Paneer"
    assert draft.items[0].variant_label == "Half"
    assert draft.items[0].qty == 1
    assert draft.verified_total == Decimal("190.00")

    # Prompt includes explicit [CURRENT_CART] and [CUSTOMER_DETAILS] with exact item, variant, quantity, and total
    prompt = build_fsm_system_prompt("Base prompt", snap, draft, "order")
    assert "[CURRENT_CART]" in prompt
    assert "1x Shahi Paneer (Half) = ₹190" in prompt
    assert "Verified Total: ₹190" in prompt
    assert "[CUSTOMER_DETAILS]" in prompt


def test_correcting_two_half_to_one_half_via_set_cart_and_absolute_quantity():
    snap = _sattvik_snapshot()
    draft = SessionDraft(
        agent_id="sattvik-1",
        session_id="s4",
        state=FSMState.COLLECTING_ITEMS,
        items=[LineItem("i-sp", "Shahi Paneer", 2, "190.00", variant_label="Half")],
    )
    assert draft.verified_total == Decimal("380.00")

    # Absolute set_item_quantity(quantity=1) overwrites 2 -> 1 (never additive 2+1=3)
    ex_qty = run(
        execute_tool(
            "set_item_quantity",
            {"item_name": "Shahi Paneer", "variant": "Half", "quantity": 1},
            draft,
            snap,
            "order",
            user_message="nahi bas 1 half",
        )
    )
    assert ex_qty.payload["ok"] is True
    assert len(draft.items) == 1 and draft.items[0].qty == 1
    assert draft.verified_total == Decimal("190.00")

    # Reset back to 2x Half and verify set_cart_items also sets exact 1x Half = 190
    draft.items[0].qty = 2
    ex_rep = run(
        execute_tool(
            "set_cart_items",
            {"items": [{"item_name": "Shahi Paneer", "variant": "Half", "quantity": 1}]},
            draft,
            snap,
            "order",
            user_message="nahi bas 1 half",
        )
    )
    assert ex_rep.payload["ok"] is True
    assert len(draft.items) == 1 and draft.items[0].qty == 1
    assert draft.verified_total == Decimal("190.00")


def test_post_llm_numeric_guard_replaces_hallucinated_960_with_450():
    from backend.services.order_fsm import enforce_verified_cart_total

    draft = SessionDraft(
        agent_id="sattvik-1",
        session_id="s5",
        state=FSMState.COLLECTING_ITEMS,
        items=[
            LineItem("i-sp", "Shahi Paneer", 1, "320.00", variant_label="Full"),
            LineItem("i-lassi", "Sweet Lassi", 1, "80.00"),
            LineItem("i-chaas", "Masala Chaas", 1, "50.00"),
        ],
    )
    assert draft.verified_total == Decimal("450.00")

    bad_reply = "Shahi Paneer Full ₹320, Sweet Lassi ₹80, Masala Chaas ₹50. Total ₹960. Aur kuch add karna hai?"
    fixed = enforce_verified_cart_total(
        bad_reply,
        draft,
        cart_mutated=True,
        user_message="Ek Shahi Paneer full, ek sweet lassi aur ek masala chaas",
    )
    assert "960" not in fixed
    assert "450" in fixed

    # Also catches omitted total on cart mutation and prepends exact summary + ₹450
    omitted_reply = "Ji, sab add kar diya hai."
    fixed2 = enforce_verified_cart_total(
        omitted_reply,
        draft,
        cart_mutated=True,
        user_message="Ek Shahi Paneer full, ek sweet lassi aur ek masala chaas",
    )
    assert "450" in fixed2
    assert "Shahi Paneer" in fixed2


def test_no_premature_name_prompt_during_item_collection_and_never_reask_name():
    snap = _sattvik_snapshot()
    draft = SessionDraft(agent_id="sattvik-1", session_id="s6", state=FSMState.BROWSING)

    # Even if LLM sets done_adding=True while user is still adding items, state stays COLLECTING_ITEMS
    ex1 = run(
        execute_tool(
            "update_draft",
            {
                "add_items": [
                    {"raw_name": "shahi paneer", "variant_hint": "Full", "qty": 1},
                    {"raw_name": "sweet lassi", "qty": 1},
                    {"raw_name": "masala chaas", "qty": 1},
                ],
                "done_adding": True,
            },
            draft,
            snap,
            "order",
            user_message="Ek Shahi Paneer full, ek sweet lassi aur ek masala chaas",
        )
    )
    assert draft.state == FSMState.COLLECTING_ITEMS
    assert draft.verified_total == Decimal("450.00")
    assert "naam" not in ex1.payload["suggested_reply"].lower()
    assert "aur kuch" in ex1.payload["suggested_reply"].lower()

    # Guard also strips any stray LLM "naam bata dijiye" during item collection
    from backend.services.order_fsm import enforce_verified_cart_total
    guarded = enforce_verified_cart_total(
        "Total ₹450 hai. Order ke liye aapka naam bata dijiye?",
        draft,
        cart_mutated=True,
        user_message="Ek Shahi Paneer full, ek sweet lassi aur ek masala chaas",
    )
    assert "naam" not in guarded.lower()
    assert "aur kuch" in guarded.lower()
    assert "450" in guarded

    # Once checkout intent arrives ("Bas itna hi, order confirm kar do"), transitions to COLLECTING_DETAILS
    ex2 = run(
        execute_tool(
            "update_draft",
            {"done_adding": True},
            draft,
            snap,
            "order",
            user_message="Bas itna hi, order confirm kar do",
        )
    )
    assert draft.state == FSMState.COLLECTING_DETAILS
    assert "naam" in ex2.payload["suggested_reply"].lower()
    assert "mobile" in ex2.payload["suggested_reply"].lower()

    # Once customer_name is set, state transitions to AWAITING_CONFIRM and never re-asks name
    ex3 = run(
        execute_tool(
            "set_customer_details",
            {"name": "Gautam", "phone": "9876543210"},
            draft,
            snap,
            "order",
            user_message="Gautam, 9876543210",
        )
    )
    assert draft.state == FSMState.AWAITING_CONFIRM
    assert draft.customer_name == "Gautam"
    assert draft.customer_phone == "9876543210"
    assert "450" in ex3.payload["suggested_reply"]
    assert "naam" not in ex3.payload["suggested_reply"].lower()


def test_awaiting_confirm_one_word_haan_commits_deterministically(monkeypatch):
    from backend.services import llm_router
    from backend.services.order_commit import CommitResult
    from backend.services.order_fsm import enforce_verified_cart_total, run_fsm_turn

    snap = _sattvik_snapshot()
    draft = SessionDraft(
        agent_id="sattvik-1",
        session_id="s-confirm-haan",
        state=FSMState.AWAITING_CONFIRM,
        customer_name="Gautam",
        customer_phone="9876543210",
        confirmation_prompted=True,
        items=[LineItem("i-sp", "Shahi Paneer", 1, "320.00", variant_label="Full")],
    )

    async def fail_if_called(*args, **kwargs):
        raise AssertionError("LLM should not be called on deterministic AWAITING_CONFIRM pure affirmative")

    monkeypatch.setattr(llm_router, "chat_with_tools", fail_if_called)

    async def ok_commit(d: SessionDraft) -> CommitResult:
        return CommitResult(status="COMMITTED", order_code="VX-7711", verified_total=d.verified_total)

    turn = run(
        run_fsm_turn(
            messages=[{"role": "user", "content": "haan"}],
            draft=draft,
            snapshot=snap,
            business_type="order",
            commit_fn=ok_commit,
        )
    )
    assert draft.state == FSMState.COMMITTED
    assert turn.committed is not None and turn.committed.order_code == "VX-7711"
    assert "#VX-7711" in turn.reply
    assert "confirm kar" not in turn.reply.lower()
    # Guard also strips any stray confirmation question post-commit
    assert "confirm kar" not in enforce_verified_cart_total(
        "Order #VX-7711 placed. Kya main ise confirm kar dun?", draft
    ).lower()


def test_awaiting_confirm_devanagari_affirmative_commits(monkeypatch):
    from backend.services import llm_router
    from backend.services.order_commit import CommitResult
    from backend.services.order_fsm import run_fsm_turn

    snap = _sattvik_snapshot()
    draft = SessionDraft(
        agent_id="sattvik-1",
        session_id="s-confirm-dev",
        state=FSMState.AWAITING_CONFIRM,
        customer_name="Gautam",
        customer_phone="9876543210",
        confirmation_prompted=True,
        items=[LineItem("i-lassi", "Sweet Lassi", 1, "80.00")],
    )

    async def fail_if_called(*args, **kwargs):
        raise AssertionError("LLM should not be needed for Devanagari pure affirmative")

    monkeypatch.setattr(llm_router, "chat_with_tools", fail_if_called)

    async def ok_commit(d: SessionDraft) -> CommitResult:
        return CommitResult(status="COMMITTED", order_code="VX-8822", verified_total=d.verified_total)

    turn = run(
        run_fsm_turn(
            messages=[{"role": "user", "content": "हाँ कर दो"}],
            draft=draft,
            snapshot=snap,
            business_type="order",
            commit_fn=ok_commit,
        )
    )
    assert draft.state == FSMState.COMMITTED
    assert turn.committed is not None and turn.committed.order_code == "VX-8822"
    assert "#VX-8822" in turn.reply


def test_awaiting_confirm_negation_or_edit_does_not_commit(monkeypatch):
    from backend.services import llm_router
    from backend.services.order_fsm import _is_pure_affirmative, run_fsm_turn

    assert _is_pure_affirmative("nahi ruko, lassi hata do") is False
    assert _is_pure_affirmative("haan par ek naan aur add karo") is False
    assert _is_pure_affirmative("नहीं रुको, लस्सी हटा दो") is False

    snap = _sattvik_snapshot()
    draft = SessionDraft(
        agent_id="sattvik-1",
        session_id="s-neg-edit",
        state=FSMState.AWAITING_CONFIRM,
        customer_name="Gautam",
        customer_phone="9876543210",
        confirmation_prompted=True,
        items=[
            LineItem("i-sp", "Shahi Paneer", 1, "320.00", variant_label="Full"),
            LineItem("i-lassi", "Sweet Lassi", 1, "80.00"),
        ],
    )
    commit_calls = []

    async def spy_commit(d: SessionDraft):
        commit_calls.append(1)
        raise AssertionError("commit_fn must NOT be called on negation/edit")

    script = [
        llm_router.ToolChatResult(
            text="",
            tool_calls=[
                llm_router.ToolCall(
                    "c1",
                    "set_cart_items",
                    {"items": [{"item_name": "Shahi Paneer", "variant": "Full", "quantity": 1}]},
                )
            ],
            provider="groq",
            model="m",
            latency_ms=20,
        ),
        llm_router.ToolChatResult(
            text="1 Shahi Paneer Full ₹320. Kya main ise confirm kar dun?",
            tool_calls=[],
            provider="groq",
            model="m",
            latency_ms=20,
        ),
    ]

    async def fake_llm(messages, tools=None, **kw):
        return script.pop(0)

    monkeypatch.setattr(llm_router, "chat_with_tools", fake_llm)
    turn = run(
        run_fsm_turn(
            messages=[{"role": "user", "content": "nahi ruko, lassi hata do"}],
            draft=draft,
            snapshot=snap,
            business_type="order",
            commit_fn=spy_commit,
        )
    )
    assert not commit_calls
    assert turn.committed is None
    assert draft.state != FSMState.COMMITTED
    assert [i.name for i in draft.items] == ["Shahi Paneer"]


def test_spoken_phone_normalization_spaces_plus91_leading_zero_and_devanagari():
    from backend.services.order_fsm import normalize_phone_digits

    assert normalize_phone_digits("+91 98765 43210") == "9876543210"
    assert normalize_phone_digits("91-98765.43210") == "9876543210"
    assert normalize_phone_digits("09876543210") == "9876543210"
    assert normalize_phone_digits("९८७६५ ४३२१०") == "9876543210"
    assert normalize_phone_digits("+९१ ९८७६५-४३२१०") == "9876543210"

    snap = _sattvik_snapshot()
    draft = SessionDraft(
        agent_id="sattvik-1",
        session_id="s-phone-norm",
        state=FSMState.COLLECTING_DETAILS,
        items=[LineItem("i-lassi", "Sweet Lassi", 1, "80.00")],
    )
    ex = run(
        execute_tool(
            "set_customer_details",
            {"name": "Gautam", "phone": "+९१ ९८७६५-४३२१०"},
            draft,
            snap,
            "order",
        )
    )
    assert ex.payload["ok"] is True
    assert draft.customer_phone == "9876543210"
