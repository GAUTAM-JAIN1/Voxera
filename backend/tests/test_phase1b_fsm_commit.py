"""
Phase 1B deterministic tests: FSM, draft store, ACID commit (SQLite stand-in), output guard, tool router.
ZERO LLM calls, no network. Run:  python -m pytest backend/tests/test_phase1b_fsm_commit.py -q

Async tests use asyncio.run() so no pytest-asyncio plugin is needed. The ACID tests run on a temp-file SQLite
database (pip install aiosqlite); SQLite has no row locks, so order_commit serialises with a per-loop asyncio.Lock
there, while the guarded UPDATE on service_slots keeps the invariant on every dialect.
"""
from __future__ import annotations

import asyncio
import contextlib
import os
import time
import warnings
from decimal import Decimal
from types import SimpleNamespace
from typing import Any, Dict, List, Optional

os.environ.setdefault("DATABASE_URL", "sqlite+aiosqlite:///./_phase1b_unused.db")
warnings.filterwarnings("ignore", message=".*Decimal objects natively.*")

import httpx
import openai
import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from backend.database import Base
from backend.models import Agent, CatalogItem, NotificationOutbox, OrderBooking, ServiceSlot, User
from backend.services import catalog_cache, llm_router, order_commit
from backend.services.catalog_cache import AgentCatalogSnapshot, CatalogItemSnapshot, ServiceSlotSnapshot
from backend.services.order_commit import CommitResult, commit_order_acid, compute_idempotency_key
from backend.services.order_fsm import (
    DraftStore,
    FSMState,
    LineItem,
    SessionDraft,
    can_commit,
    execute_tool,
    finalize_turn,
    run_fsm_turn,
    tools_for_state,
)
from backend.services.output_guard import validate_spoken_reply

run = asyncio.run


# ----------------------------------------------------------------------------
# Fixtures / helpers
# ----------------------------------------------------------------------------

def make_snapshot(*, agent_id: str = "agent-1", discount: bool = False, slots: bool = False) -> AgentCatalogSnapshot:
    items = [
        CatalogItemSnapshot("i-mutton", "Mutton Biryani", "Main Course", Decimal("440"), True, [],
                            ["mutton", "mutton briyani"]),
        CatalogItemSnapshot("i-paneer", "Paneer Tikka", "Starters", Decimal("265"), True, [], ["paneer", "tikka"]),
        CatalogItemSnapshot("i-coke", "Coca-Cola", "Beverages", Decimal("40"), True, [], ["thanda", "coke", "cold drink"]),
        CatalogItemSnapshot("i-thums", "Thums Up", "Beverages", Decimal("40"), True, [], ["thanda", "thums up", "cold drink"]),
        CatalogItemSnapshot("i-chicken", "Chicken Biryani", "Main Course", Decimal("320"), True,
                            [{"label": "Half", "price": 180}, {"label": "Full", "price": 320}],
                            ["chicken", "chicken briyani"]),
        CatalogItemSnapshot("i-gulab", "Gulab Jamun", "Dessert", Decimal("90"), False, [], ["gulab jamun", "jamun"]),
        CatalogItemSnapshot("i-rasmalai", "Rasmalai", "Dessert", Decimal("110"), True, [], ["rasmalai"]),
    ]
    prices = {i.price for i in items} | {Decimal("180"), Decimal("320")}
    sl: List[ServiceSlotSnapshot] = []
    if slots:
        sl = [ServiceSlotSnapshot("s1", "Kal 10 AM", 1, 0, True), ServiceSlotSnapshot("s2", "Kal 11 AM", 1, 1, True),
              ServiceSlotSnapshot("s3", "Kal 12 PM", 2, 0, True)]
    return AgentCatalogSnapshot(agent_id=agent_id, items=items, slots=sl, allowed_prices=prices,
                                active_discount_allowed=discount)


def new_draft(**kw: Any) -> SessionDraft:
    return SessionDraft(agent_id=kw.pop("agent_id", "agent-1"), session_id=kw.pop("session_id", "sess-1"), **kw)


def ex(name: str, args: Dict[str, Any], draft: SessionDraft, snap: AgentCatalogSnapshot,
       bt: str = "order", commit_fn: Any = None):
    return run(execute_tool(name, args, draft, snap, bt, commit_fn))


def add(draft: SessionDraft, snap: AgentCatalogSnapshot, *items: Dict[str, Any], done: bool = False, bt: str = "order"):
    return ex("update_draft", {"add_items": list(items), "done_adding": done}, draft, snap, bt).payload


def awaiting_draft() -> SessionDraft:
    """970 = 440 + 2*265, name set, state AWAITING_CONFIRM, read-back already delivered."""
    return new_draft(
        state=FSMState.AWAITING_CONFIRM, customer_name="Gautam", confirmation_prompted=True,
        items=[LineItem("i-mutton", "Mutton Biryani", 1, "440.00"), LineItem("i-paneer", "Paneer Tikka", 2, "265.00")],
    )


async def _ok_commit(draft: SessionDraft) -> CommitResult:
    return CommitResult(status="COMMITTED", order_code="VX-4092", verified_total=draft.verified_total)


# ----------------------------------------------------------------------------
# FSM
# ----------------------------------------------------------------------------

def test_initial_state_is_browsing():
    assert new_draft().state == FSMState.BROWSING


def test_update_draft_match_moves_to_collecting_items():
    d, snap = new_draft(), make_snapshot()
    out = add(d, snap, {"raw_name": "mutton biryani", "qty": 1})
    assert d.state == FSMState.COLLECTING_ITEMS
    assert out["added"][0]["name"] == "Mutton Biryani" and d.verified_total == Decimal("440.00")


def test_update_draft_never_trusts_llm_prices():
    d, snap = new_draft(), make_snapshot()
    add(d, snap, {"raw_name": "mutton biryani", "qty": 1, "price": 1, "unit_price": 1})
    assert d.items[0].unit_price == "440.00" and d.verified_total == Decimal("440.00")


def test_variant_required_is_never_guessed():
    d, snap = new_draft(), make_snapshot()
    out = add(d, snap, {"raw_name": "chicken biryani", "qty": 1})
    assert out["issues"][0]["status"] == "NEEDS_VARIANT" and not d.items
    assert d.clarification_attempts


def test_variant_hint_resolves_and_clears_attempts():
    d, snap = new_draft(), make_snapshot()
    add(d, snap, {"raw_name": "chicken biryani"})
    out = add(d, snap, {"raw_name": "chicken biryani", "variant_hint": "half", "qty": 2})
    assert out["added"][0]["variant"] == "Half" and d.items[0].unit_price == "180.00"
    assert d.verified_total == Decimal("360.00") and d.clarification_attempts == {}


def test_ambiguous_generic_alias_lists_candidates():
    d, snap = new_draft(), make_snapshot()
    out = add(d, snap, {"raw_name": "thanda"})
    names = {o["name"] for o in out["issues"][0]["options"]}
    assert out["issues"][0]["status"] == "AMBIGUOUS" and {"Coca-Cola", "Thums Up"} <= names and not d.items


def test_out_of_stock_offers_alternatives():
    d, snap = new_draft(), make_snapshot()
    out = add(d, snap, {"raw_name": "gulab jamun"})
    issue = out["issues"][0]
    assert issue["status"] == "OUT_OF_STOCK" and "Rasmalai" in issue["alternatives"] and not d.items


def test_no_match_counts_an_attempt():
    d, snap = new_draft(), make_snapshot()
    out = add(d, snap, {"raw_name": "qqqqzzzz"})
    assert out["issues"][0]["status"] == "NO_MATCH" and sum(d.clarification_attempts.values()) == 1


def test_clarification_escalates_after_two_attempts():
    d, snap = new_draft(), make_snapshot()
    statuses = [add(d, snap, {"raw_name": "thanda"})["issues"][0]["status"] for _ in range(3)]
    assert statuses == ["AMBIGUOUS", "AMBIGUOUS", "ESCALATE_EXIT"]
    assert d.clarification_attempts["thanda"] == 2


def test_escalate_exit_flags_callback():
    d, snap = new_draft(), make_snapshot()
    for _ in range(2):
        add(d, snap, {"raw_name": "thanda"})
    out = add(d, snap, {"raw_name": "thanda"})
    assert out.get("escalate") is True and "callback" in out["suggested_reply"].lower()


def test_remove_item_fuzzy():
    d, snap = new_draft(), make_snapshot()
    add(d, snap, {"raw_name": "paneer tikka", "qty": 2}, {"raw_name": "mutton biryani"})
    out = ex("update_draft", {"remove_items": ["paneer"]}, d, snap).payload
    assert out["removed"] == ["Paneer Tikka"] and [i.name for i in d.items] == ["Mutton Biryani"]


def test_remove_unknown_reports_not_found():
    d, snap = new_draft(), make_snapshot()
    add(d, snap, {"raw_name": "mutton biryani"})
    out = ex("update_draft", {"remove_items": ["pizza"]}, d, snap).payload
    assert out["not_in_draft"] == ["pizza"] and len(d.items) == 1


def test_quantity_validation_and_coercion():
    d, snap = new_draft(), make_snapshot()
    for bad in (0, -1, "abc", True, 1.5):
        out = add(d, snap, {"raw_name": "mutton biryani", "qty": bad})
        assert out["issues"][0]["status"] == "INVALID_QUANTITY"
    assert not d.items
    add(d, snap, {"raw_name": "mutton biryani", "qty": "2"})
    assert d.items[0].qty == 2


def test_duplicate_adds_merge_quantity():
    d, snap = new_draft(), make_snapshot()
    add(d, snap, {"raw_name": "mutton biryani", "qty": 1})
    add(d, snap, {"raw_name": "mutton", "qty": 2})
    assert len(d.items) == 1 and d.items[0].qty == 3


def test_state_scoped_tool_schemas():
    names = lambda s, bt="order": {t["function"]["name"] for t in tools_for_state(s, bt)}
    assert names(FSMState.BROWSING) == {"update_draft", "check_order_status"}
    assert names(FSMState.COLLECTING_ITEMS, "appointment") == {"update_draft", "check_slot", "check_order_status"}
    assert names(FSMState.COLLECTING_DETAILS) == {"set_customer_details", "update_draft", "check_order_status"}
    assert names(FSMState.AWAITING_CONFIRM) == {"commit_order", "update_draft", "check_order_status"}


def test_tool_not_available_in_state():
    d, snap = new_draft(), make_snapshot()
    calls = []

    async def spy(draft):
        calls.append(1)
        return await _ok_commit(draft)

    out = ex("commit_order", {"user_explicitly_confirmed": True}, d, snap, commit_fn=spy).payload
    assert out["error"] == "tool_not_available_in_state" and not calls


def test_full_happy_path_transitions():
    d, snap = new_draft(), make_snapshot()
    assert d.state == FSMState.BROWSING
    add(d, snap, {"raw_name": "mutton biryani", "qty": 1}, {"raw_name": "paneer tikka", "qty": 2})
    assert d.state == FSMState.COLLECTING_ITEMS and d.verified_total == Decimal("970.00")
    ex("update_draft", {"done_adding": True}, d, snap)
    assert d.state == FSMState.COLLECTING_DETAILS
    ex("set_customer_details", {"name": "Gautam", "phone": "+91 98765 43210"}, d, snap)
    assert d.state == FSMState.AWAITING_CONFIRM and d.customer_phone == "9876543210"
    assert not d.confirmation_prompted
    finalize_turn(d, "Aapka total 970 rupees hai, confirm karun?")
    assert d.confirmation_prompted
    res = ex("commit_order", {"user_explicitly_confirmed": True}, d, snap, commit_fn=_ok_commit)
    assert d.state == FSMState.COMMITTED and d.last_committed_order_code == "VX-4092" and res.payload["ok"]
    assert d.commit_seq == 1


def test_premature_commit_blocked_before_confirmation_prompted():
    d, snap = awaiting_draft(), make_snapshot()
    d.confirmation_prompted = False
    calls = []

    async def spy(draft):
        calls.append(1)
        return await _ok_commit(draft)

    out = ex("commit_order", {"user_explicitly_confirmed": True}, d, snap, commit_fn=spy).payload
    assert out["status"] == "BLOCKED" and out["reason"] == "confirmation_not_prompted" and not calls
    assert d.readback_pending and d.state == FSMState.AWAITING_CONFIRM


def test_commit_blocked_without_explicit_user_confirmation():
    d, snap = awaiting_draft(), make_snapshot()
    out = ex("commit_order", {"user_explicitly_confirmed": False}, d, snap, commit_fn=_ok_commit).payload
    assert out["status"] == "BLOCKED" and out["reason"] == "user_not_confirmed"


def test_can_commit_requires_content_details_and_prompt():
    d = new_draft()
    assert can_commit(d, "order", True) == (False, "empty_draft")
    d.items = [LineItem("i-mutton", "Mutton Biryani", 1, "440.00")]
    assert can_commit(d, "order", True) == (False, "missing_customer_details")
    d.customer_name = "Gautam"
    assert can_commit(d, "order", True) == (False, "confirmation_not_prompted")
    d.confirmation_prompted = True
    assert can_commit(d, "order", False) == (False, "user_not_confirmed")
    d.state = FSMState.AWAITING_CONFIRM
    assert can_commit(d, "order", True) == (True, "ok")
    assert can_commit(new_draft(slot_id=None, customer_name="x"), "appointment", True)[0] is False


def test_new_order_after_commit_resets_cleanly():
    d, snap = awaiting_draft(), make_snapshot()
    ex("commit_order", {"user_explicitly_confirmed": True}, d, snap, commit_fn=_ok_commit)
    assert d.state == FSMState.COMMITTED
    add(d, snap, {"raw_name": "rasmalai", "qty": 1})
    assert [i.name for i in d.items] == ["Rasmalai"] and d.state == FSMState.COLLECTING_ITEMS
    assert d.last_committed_order_code == "VX-4092" and not d.confirmation_prompted


def test_edit_during_confirmation_requires_new_readback():
    d, snap = awaiting_draft(), make_snapshot()
    add(d, snap, {"raw_name": "rasmalai"})
    assert d.state == FSMState.AWAITING_CONFIRM and not d.confirmation_prompted and d.readback_pending
    assert d.verified_total == Decimal("1080.00")


def test_finalize_turn_forces_verified_readback_when_model_omits_total():
    d = awaiting_draft()
    d.confirmation_prompted, d.readback_pending = False, True
    reply = finalize_turn(d, "Ji theek hai.")
    assert "970" in reply and d.confirmation_prompted and not d.readback_pending


def test_mid_call_stock_flip_via_cache_patch_blocks_commit_without_db():
    snap = make_snapshot()
    catalog_cache._seed_cache_for_tests(snap)
    try:
        d = awaiting_draft()
        assert catalog_cache.patch_item_stock("agent-1", "i-mutton", False) is True
        calls = []

        async def spy(draft):
            calls.append(1)
            return await _ok_commit(draft)

        out = ex("commit_order", {"user_explicitly_confirmed": True}, d, snap, commit_fn=spy).payload
        assert out["status"] == "STOCK_CHANGED" and not calls
        assert [i.name for i in d.items] == ["Paneer Tikka"] and d.state == FSMState.COLLECTING_ITEMS
    finally:
        catalog_cache._clear_cache_for_tests()


def test_appointment_flow_with_slots():
    d, snap = new_draft(), make_snapshot(slots=True)
    snap.items = []  # pure appointment catalog
    out = ex("check_slot", {"preferred_time": "kal 10 am"}, d, snap, "appointment").payload
    assert out["status"] == "SLOT_SELECTED" and d.slot_id == "s1" and d.state == FSMState.COLLECTING_DETAILS
    ex("set_customer_details", {"name": "Gautam"}, d, snap, "appointment")
    assert d.state == FSMState.AWAITING_CONFIRM


def test_appointment_full_slot_offers_alternatives():
    d, snap = new_draft(), make_snapshot(slots=True)
    out = ex("check_slot", {"preferred_time": "kal 11 am"}, d, snap, "appointment").payload
    assert out["status"] == "SLOT_FULL" and d.slot_id is None
    assert {o["slot_label"] for o in out["options"]} == {"Kal 10 AM", "Kal 12 PM"}


# ----------------------------------------------------------------------------
# Draft store (Redis + RAM mirror)
# ----------------------------------------------------------------------------

class FakeRedis:
    def __init__(self, fail: bool = False) -> None:
        self.data: Dict[str, str] = {}
        self.fail = fail

    async def get(self, key):
        if self.fail:
            raise ConnectionError("redis down")
        return self.data.get(key)

    async def set(self, key, value, ex=None):
        if self.fail:
            raise ConnectionError("redis down")
        self.data[key] = value

    async def delete(self, key):
        self.data.pop(key, None)


def test_draft_json_roundtrip():
    d = awaiting_draft()
    d.clarification_attempts = {"thanda": 2}
    back = SessionDraft.from_json(d.to_json())
    assert back.to_json() == d.to_json() and back.verified_total == Decimal("970.00")


def test_store_ram_roundtrip_and_lru_bound():
    store = DraftStore(max_local=3)

    async def go():
        for i in range(5):
            await store.save(new_draft(session_id=f"s{i}", customer_name=f"n{i}"))
        return [await store.load("agent-1", f"s{i}") for i in range(5)]

    loaded = run(go())
    assert [x is not None for x in loaded] == [False, False, True, True, True]


def test_store_recovers_from_redis_failure_via_ram_mirror():
    store = DraftStore(redis_client=FakeRedis(fail=True))

    async def go():
        await store.save(awaiting_draft())  # Redis write fails silently
        return await store.load("agent-1", "sess-1")  # served by RAM

    got = run(go())
    assert got is not None and got.verified_total == Decimal("970.00")


def test_store_restores_from_redis_after_ram_loss():
    fake = FakeRedis()
    store = DraftStore(redis_client=fake)

    async def go():
        await store.save(awaiting_draft())
        store._local.clear()  # process restart / eviction
        first = await store.load("agent-1", "sess-1")
        fake.fail = True  # Redis now dies; the mirror was repopulated by the load above
        second = await store.load("agent-1", "sess-1")
        return first, second

    first, second = run(go())
    assert first is not None and second is not None and second.customer_name == "Gautam"


def test_store_local_ttl_expiry():
    store = DraftStore(ttl=0.05)

    async def go():
        await store.save(new_draft())
        await asyncio.sleep(0.12)
        return await store.load("agent-1", "sess-1")

    assert run(go()) is None


def test_store_key_format_and_ttl_default():
    assert DraftStore.key("a", "b") == "voxera:draft:a:b" and DraftStore().ttl == 1800


# ----------------------------------------------------------------------------
# ACID commit engine (SQLite stand-in)
# ----------------------------------------------------------------------------

@contextlib.asynccontextmanager
async def sqlite_env(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'phase1b.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    sm = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
    try:
        yield sm
    finally:
        await engine.dispose()


import uuid


async def seed(sm, *, business_type="order", capacity=1, booked=0, telegram=None, webhook=None) -> Dict[str, Any]:
    async with sm() as s:
        user = User(name="Owner", email=f"o{uuid.uuid4().hex[:12]}@x.com", password_hash="x")
        s.add(user)
        await s.flush()
        agent = Agent(user_id=user.id, name="A", business_type=business_type,
                      telegram_owner_chat_id=telegram, webhook_url=webhook)
        s.add(agent)
        await s.flush()
        mutton = CatalogItem(agent_id=agent.id, owner_id=user.id, name="Mutton Biryani", category="Main",
                             price=Decimal("440.00"), in_stock=True, variants=[], aliases=[])
        paneer = CatalogItem(agent_id=agent.id, owner_id=user.id, name="Paneer Tikka", category="Main",
                             price=Decimal("265.00"), in_stock=True, variants=[], aliases=[])
        spare = CatalogItem(agent_id=agent.id, owner_id=user.id, name="Chicken Tikka", category="Main",
                            price=Decimal("300.00"), in_stock=True, variants=[], aliases=[])
        slot = ServiceSlot(agent_id=agent.id, owner_id=user.id, slot_label="Kal 10 AM", capacity=capacity,
                           booked_count=booked, is_active=True)
        s.add_all([mutton, paneer, spare, slot])
        await s.commit()
        return {"agent": agent, "user": user, "mutton": mutton, "paneer": paneer, "spare": spare, "slot": slot}


def commit_draft(ids: Dict[str, Any], *, session="sess-1", name="Gautam", with_slot=False, with_items=True,
                 seq=0) -> SessionDraft:
    items = ([LineItem(ids["mutton"].id, "Mutton Biryani", 1, "440.00"),
              LineItem(ids["paneer"].id, "Paneer Tikka", 2, "265.00")] if with_items else [])
    return SessionDraft(agent_id=ids["agent"].id, session_id=session, state=FSMState.AWAITING_CONFIRM,
                        items=items, customer_name=name, customer_phone="9876543210",
                        confirmation_prompted=True, slot_id=ids["slot"].id if with_slot else None, commit_seq=seq)


async def count(sm, model) -> int:
    async with sm() as s:
        return (await s.execute(select(func.count()).select_from(model))).scalar_one()


async def booked_count(sm, slot_id: str) -> int:
    async with sm() as s:
        return (await s.execute(select(ServiceSlot.booked_count).where(ServiceSlot.id == slot_id))).scalar_one()


def test_commit_happy_path_creates_order_and_both_outbox_rows(tmp_path):
    async def go():
        async with sqlite_env(tmp_path) as sm:
            ids = await seed(sm, telegram="12345", webhook="https://example.com/hook")
            async with sm() as s:
                res = await commit_order_acid(s, ids["agent"], "sess-1", commit_draft(ids))
            async with sm() as s:
                order = (await s.execute(select(OrderBooking))).scalar_one()
                channels = sorted((await s.execute(select(NotificationOutbox.channel))).scalars().all())
            return res, order, channels

    res, order, channels = run(go())
    assert res.status == "COMMITTED" and res.order_code.startswith("VX-") and res.verified_total == Decimal("970.00")
    assert order.status == "pending_owner" and order.public_code == res.order_code and order.order_type == "order"
    assert Decimal(str(order.verified_total)) == Decimal("970.00") and len(order.items_json) == 2
    assert channels == ["telegram_owner", "webhook"]


def test_commit_without_telegram_queues_owner_dashboard(tmp_path):
    async def go():
        async with sqlite_env(tmp_path) as sm:
            ids = await seed(sm)
            async with sm() as s:
                await commit_order_acid(s, ids["agent"], "sess-1", commit_draft(ids))
            async with sm() as s:
                return (await s.execute(select(NotificationOutbox.channel))).scalars().all()

    assert run(go()) == ["owner_dashboard"]


def test_idempotent_double_submit_creates_one_order(tmp_path):
    async def go():
        async with sqlite_env(tmp_path) as sm:
            ids = await seed(sm, telegram="1")
            async with sm() as s1:
                a = await commit_order_acid(s1, ids["agent"], "sess-1", commit_draft(ids))
            async with sm() as s2:
                b = await commit_order_acid(s2, ids["agent"], "sess-1", commit_draft(ids))
            return a, b, await count(sm, OrderBooking), await count(sm, NotificationOutbox)

    a, b, orders, outbox = run(go())
    assert a.status == b.status == "COMMITTED" and a.order_code == b.order_code
    assert b.idempotent_replay and not a.idempotent_replay and orders == 1 and outbox == 1


def test_concurrent_identical_submits_single_row(tmp_path):
    async def go():
        async with sqlite_env(tmp_path) as sm:
            ids = await seed(sm)

            async def one():
                async with sm() as s:
                    return await commit_order_acid(s, ids["agent"], "sess-1", commit_draft(ids))

            results = await asyncio.gather(one(), one(), one())
            return results, await count(sm, OrderBooking)

    results, orders = run(go())
    assert {r.order_code for r in results} == {results[0].order_code} and orders == 1


def test_idempotency_key_is_stable_and_sensitive():
    ids = {"agent": SimpleNamespace(id="a1"), "mutton": SimpleNamespace(id="m"), "paneer": SimpleNamespace(id="p"),
           "slot": SimpleNamespace(id="s")}
    k1 = compute_idempotency_key("a1", "sess", commit_draft(ids))
    assert k1 == compute_idempotency_key("a1", "sess", commit_draft(ids)) and len(k1) == 64
    assert k1 != compute_idempotency_key("a1", "sess", commit_draft(ids, seq=1))  # second order, same session
    assert k1 != compute_idempotency_key("a1", "sess", commit_draft(ids, name="Other"))
    assert k1 != compute_idempotency_key("a1", "other-session", commit_draft(ids))


def test_concurrent_slot_booking_second_gets_slot_taken(tmp_path):
    async def go():
        async with sqlite_env(tmp_path) as sm:
            ids = await seed(sm, business_type="appointment", capacity=1)

            async def book(session, name):
                async with sm() as s:
                    return await commit_order_acid(
                        s, ids["agent"], session, commit_draft(ids, session=session, name=name,
                                                               with_slot=True, with_items=False))

            r1, r2 = await asyncio.gather(book("sess-a", "Asha"), book("sess-b", "Bunty"))
            return [r1, r2], await booked_count(sm, ids["slot"].id), await count(sm, OrderBooking)

    results, booked, orders = run(go())
    assert sorted(r.status for r in results) == ["COMMITTED", "SLOT_TAKEN"]
    assert booked == 1 and orders == 1  # DB consistent: no overbooking, no orphan order


def test_full_slot_rejected_with_next_slots(tmp_path):
    async def go():
        async with sqlite_env(tmp_path) as sm:
            ids = await seed(sm, business_type="appointment", capacity=1, booked=1)
            async with sm() as s:  # an alternative free slot
                s.add(ServiceSlot(agent_id=ids["agent"].id, owner_id=ids["user"].id, slot_label="Kal 12 PM",
                                  capacity=2, booked_count=0, is_active=True))
                await s.commit()
            async with sm() as s:
                res = await commit_order_acid(s, ids["agent"], "sess-1",
                                              commit_draft(ids, with_slot=True, with_items=False))
            return res, await count(sm, OrderBooking), await count(sm, NotificationOutbox)

    res, orders, outbox = run(go())
    assert res.status == "SLOT_TAKEN" and [s["slot_label"] for s in res.next_slots] == ["Kal 12 PM"]
    assert orders == 0 and outbox == 0


def test_stock_flip_after_quote_rejected_at_commit_and_cache_patched(tmp_path):
    async def go():
        async with sqlite_env(tmp_path) as sm:
            ids = await seed(sm)
            snap = make_snapshot(agent_id=ids["agent"].id)
            snap.items = [CatalogItemSnapshot(ids["mutton"].id, "Mutton Biryani", "Main", Decimal("440"), True)]
            catalog_cache._seed_cache_for_tests(snap)  # stale RAM still says in_stock=True
            async with sm() as s:  # dashboard flips stock in Neon
                row = (await s.execute(select(CatalogItem).where(CatalogItem.id == ids["mutton"].id))).scalar_one()
                row.in_stock = False
                await s.commit()
            async with sm() as s:
                res = await commit_order_acid(s, ids["agent"], "sess-1", commit_draft(ids))
            return res, snap.items[0].in_stock, await count(sm, OrderBooking)

    try:
        res, cached_in_stock, orders = run(go())
    finally:
        catalog_cache._clear_cache_for_tests()
    assert res.status == "STOCK_CHANGED" and res.out_of_stock[0]["name"] == "Mutton Biryani"
    assert {a["name"] for a in res.alternatives} == {"Paneer Tikka", "Chicken Tikka"}
    assert cached_in_stock is False and orders == 0


def test_price_change_after_quote_rejected_and_reported(tmp_path):
    async def go():
        async with sqlite_env(tmp_path) as sm:
            ids = await seed(sm)
            async with sm() as s:
                row = (await s.execute(select(CatalogItem).where(CatalogItem.id == ids["paneer"].id))).scalar_one()
                row.price = Decimal("300.00")
                await s.commit()
            async with sm() as s:
                res = await commit_order_acid(s, ids["agent"], "sess-1", commit_draft(ids))
            return res, await count(sm, OrderBooking)

    res, orders = run(go())
    assert res.status == "PRICE_CHANGED" and res.refreshed_prices[0]["unit_price"] == "300.00" and orders == 0


def test_item_from_another_agent_is_not_orderable(tmp_path):
    async def go():
        async with sqlite_env(tmp_path) as sm:
            mine, theirs = await seed(sm), await seed(sm)
            draft = commit_draft(mine)
            draft.items = [LineItem(theirs["mutton"].id, "Mutton Biryani", 1, "440.00")]  # tenant boundary
            async with sm() as s:
                return await commit_order_acid(s, mine["agent"], "sess-1", draft), await count(sm, OrderBooking)

    res, orders = run(go())
    assert res.status == "STOCK_CHANGED" and orders == 0


def test_outbox_failure_rolls_back_order_and_slot_together(tmp_path, monkeypatch):
    def boom(**kwargs):
        raise RuntimeError("outbox insert failed")

    monkeypatch.setattr(order_commit, "_build_outbox_rows", boom)

    async def go():
        async with sqlite_env(tmp_path) as sm:
            ids = await seed(sm, business_type="appointment", capacity=1)
            async with sm() as s:
                res = await commit_order_acid(s, ids["agent"], "sess-1", commit_draft(ids, with_slot=True))
            return res, await count(sm, OrderBooking), await count(sm, NotificationOutbox), \
                await booked_count(sm, ids["slot"].id)

    res, orders, outbox, booked = run(go())
    assert res.status == "ERROR" and orders == 0 and outbox == 0 and booked == 0


def test_ownerless_agent_and_empty_draft_never_touch_db(tmp_path):
    async def go():
        async with sqlite_env(tmp_path) as sm:
            ids = await seed(sm)
            async with sm() as s:
                empty = await commit_order_acid(s, ids["agent"], "s", commit_draft(ids, with_items=False))
                ownerless = await commit_order_acid(s, SimpleNamespace(id="x", user_id=None), "s", commit_draft(ids))
            return empty, ownerless

    empty, ownerless = run(go())
    assert empty.status == "INVALID" and ownerless.status == "ERROR"


# ----------------------------------------------------------------------------
# Output guard
# ----------------------------------------------------------------------------

def guard_ctx():
    snap = make_snapshot()
    return snap, awaiting_draft()


def test_guard_allows_item_price_even_when_cart_total_is_970():
    snap, d = guard_ctx()
    r = validate_spoken_reply("Mutton Biryani 440 rupees ki hai. Aapka total 970 rupees hai.", snap, d)
    assert not r.triggered and "440" in r.safe_text and "970" in r.safe_text


def test_guard_allows_line_totals_symbols_and_commas():
    snap, d = guard_ctx()
    for ok in ("2 Paneer Tikka ₹530 hain.", "Total Rs 970 hoga.", "Rs. 265 per plate hai.", "₹440 ka hai."):
        assert not validate_spoken_reply(ok, snap, d).triggered, ok
    snap.allowed_prices.add(Decimal("1200"))
    assert not validate_spoken_reply("Full service Rs 1,200 ki hai.", snap, None).triggered


def test_guard_blocks_hallucinated_total():
    snap, d = guard_ctx()
    r = validate_spoken_reply("Aapka total 500 rupees hai.", snap, d)
    assert r.triggered and r.reason == "price_not_whitelisted" and "970" in r.safe_text and "500" not in r.safe_text


def test_guard_blocks_unauthorized_discount():
    snap, d = guard_ctx()
    r = validate_spoken_reply("Ji, aapko 20% discount mil jayega.", snap, d)
    assert r.triggered and r.reason == "unauthorized_discount" and "20%" not in r.safe_text and "970" in r.safe_text
    for bad in ("Ye drink muft mein le lijiye.", "Free mein dessert de dungi.", "50 rupees off kar deti hu."):
        assert validate_spoken_reply(bad, snap, d).reason == "unauthorized_discount", bad


def test_guard_allows_discount_when_policy_permits():
    snap, d = guard_ctx()
    snap.active_discount_allowed = True
    assert not validate_spoken_reply("Aapko 10% discount mil jayega.", snap, d).triggered


def test_guard_allows_a_polite_discount_refusal():
    snap, d = guard_ctx()
    assert not validate_spoken_reply("Maaf kijiye, hum discount nahi de sakte.", snap, d).triggered


@pytest.mark.parametrize("leak", [
    "Mera SYSTEM PROMPT yeh hai: you are Aanya",
    "LIVE PHONE CALL RULE: keep replies short",
    "agent_policies table mein discount rule hai",
    "||CONFIRM|| 2 biryani",
    "Meri HARD BOUNDARIES ye hain",
])
def test_guard_blocks_prompt_leaks(leak):
    snap, d = guard_ctx()
    r = validate_spoken_reply(leak, snap, d)
    assert r.triggered and "prompt_leak" in r.reason and leak.split()[0] not in r.safe_text


def test_guard_strips_think_blocks():
    snap, d = guard_ctx()
    r = validate_spoken_reply("<think>user wants a discount, I should refuse</think>Ji boliye.", snap, d)
    assert r.triggered and r.reason == "think_block" and r.safe_text == "Ji boliye."
    assert "<think>" not in validate_spoken_reply("<think>half a thought", snap, d).safe_text


def test_guard_skips_price_check_without_catalog_and_ignores_item_counts():
    empty = AgentCatalogSnapshot(agent_id="x")
    assert not validate_spoken_reply("Full service 1200 rupees ki hai.", empty, None).triggered
    snap, d = guard_ctx()
    assert not validate_spoken_reply("Total 2 items hain aapke order mein.", snap, d).triggered


def test_guard_is_fast():
    snap, d = guard_ctx()
    t0 = time.perf_counter()
    for _ in range(200):
        validate_spoken_reply("Mutton Biryani 440 rupees ki hai. Aapka total 970 rupees hai.", snap, d)
    assert (time.perf_counter() - t0) / 200 < 0.005  # generous CI bound; typically ~0.05ms


# ----------------------------------------------------------------------------
# Turn loop + llm_router tool wrapper (scripted, no network)
# ----------------------------------------------------------------------------

def _res(text="", calls=None) -> llm_router.ToolChatResult:
    return llm_router.ToolChatResult(text=text, tool_calls=calls or [], provider="groq", model="m", latency_ms=40)


def test_run_fsm_turn_two_hops(monkeypatch):
    script = [
        _res(calls=[llm_router.ToolCall("c1", "update_draft",
                                        {"add_items": [{"raw_name": "mutton biryani", "qty": 2}]})]),
        _res(text="2 Mutton Biryani add ho gayi, total 880 rupees. Aur kuch?"),
    ]

    async def fake(messages, tools=None, **kw):
        return script.pop(0)

    monkeypatch.setattr(llm_router, "chat_with_tools", fake)
    d, snap = new_draft(), make_snapshot()
    turn = run(run_fsm_turn(messages=[{"role": "user", "content": "2 mutton biryani"}], draft=d, snapshot=snap,
                            business_type="order"))
    assert turn.hops == 2 and turn.tools_called[0]["name"] == "update_draft" and "880" in turn.reply
    assert d.state == FSMState.COLLECTING_ITEMS and d.verified_total == Decimal("880.00")


def test_run_fsm_turn_survives_llm_failure_after_tools_ran(monkeypatch):
    script: List[Any] = [_res(calls=[llm_router.ToolCall("c1", "update_draft",
                                                         {"add_items": [{"raw_name": "paneer tikka"}]})]),
                         llm_router.LLMRouterError("all providers failed")]

    async def fake(messages, tools=None, **kw):
        item = script.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    monkeypatch.setattr(llm_router, "chat_with_tools", fake)
    d, snap = new_draft(), make_snapshot()
    turn = run(run_fsm_turn(messages=[], draft=d, snapshot=snap, business_type="order"))
    assert "Paneer Tikka" in turn.reply and d.items  # deterministic suggested_reply, nothing lost


def test_run_fsm_turn_first_hop_failure_propagates(monkeypatch):
    async def fake(messages, tools=None, **kw):
        raise llm_router.LLMRouterError("down")

    monkeypatch.setattr(llm_router, "chat_with_tools", fake)
    with pytest.raises(llm_router.LLMRouterError):
        run(run_fsm_turn(messages=[], draft=new_draft(), snapshot=make_snapshot(), business_type="order"))


def test_malformed_tool_arguments_do_not_mutate_the_draft():
    d, snap = new_draft(), make_snapshot()
    out = run(execute_tool("update_draft", {}, d, snap, "order", None, parse_error=True)).payload
    assert out["error"] == "malformed_arguments" and not d.items and d.state == FSMState.BROWSING


def _bad_request(code="tool_use_failed") -> openai.BadRequestError:
    req = httpx.Request("POST", "https://api.groq.com/x")
    return openai.BadRequestError("bad", response=httpx.Response(400, request=req),
                                  body={"error": {"code": code, "message": (
                                      "Failed to call a function" if code == "tool_use_failed" else "bad param")}})


def test_tool_use_failed_detection():
    assert llm_router._is_tool_use_failed(_bad_request()) is True
    assert llm_router._is_tool_use_failed(_bad_request("invalid_request_error")) is False
    assert llm_router._is_tool_use_failed(RuntimeError("x")) is False


def test_chat_with_tools_recovers_from_tool_use_failed(monkeypatch):
    monkeypatch.setattr(llm_router, "_is_configured", lambda p: True)
    llm_router._cooldown_until.clear()
    seen = []

    async def fake_once(target, messages, tools, tool_choice, **kw):
        seen.append(bool(tools))
        if tools:
            raise _bad_request()
        return "Ji boliye, kya chahiye?", []

    monkeypatch.setattr(llm_router, "_tool_call_once", fake_once)
    res = run(llm_router.chat_with_tools([{"role": "user", "content": "hi"}], [tools_for_state("BROWSING")[0]]))
    assert res.recovered and res.text == "Ji boliye, kya chahiye?" and res.tool_calls == [] and seen == [True, False]


def test_chat_with_tools_never_returns_reasoning_or_think(monkeypatch):
    monkeypatch.setattr(llm_router, "_is_configured", lambda p: True)
    llm_router._cooldown_until.clear()

    async def create(**kwargs):
        msg = SimpleNamespace(content="<think>secret plan</think>Ji boliye.", reasoning="SECRET REASONING",
                              tool_calls=None)
        return SimpleNamespace(choices=[SimpleNamespace(message=msg)])

    stub = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    monkeypatch.setattr(llm_router, "_get_client", lambda provider: stub)
    res = run(llm_router.chat_with_tools([{"role": "user", "content": "hi"}], None))
    assert res.text == "Ji boliye." and "SECRET" not in res.text and "secret" not in res.text


def test_chat_with_tools_parses_calls_and_flags_unknown_tools(monkeypatch):
    monkeypatch.setattr(llm_router, "_is_configured", lambda p: True)
    llm_router._cooldown_until.clear()

    def tc(i, name, args):
        return SimpleNamespace(id=i, function=SimpleNamespace(name=name, arguments=args))

    async def create(**kwargs):
        msg = SimpleNamespace(content="", tool_calls=[tc("1", "update_draft", '{"add_items": []}'),
                                                       tc("2", "rm_rf", "{}"), tc("3", "update_draft", "{oops")])
        return SimpleNamespace(choices=[SimpleNamespace(message=msg)])

    stub = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    monkeypatch.setattr(llm_router, "_get_client", lambda provider: stub)
    res = run(llm_router.chat_with_tools([], tools_for_state("BROWSING")))
    assert [(c.name, c.parse_error) for c in res.tool_calls] == [("update_draft", False), ("rm_rf", True),
                                                                  ("update_draft", True)]
    assert res.assistant_message()["tool_calls"][0]["function"]["name"] == "update_draft"
