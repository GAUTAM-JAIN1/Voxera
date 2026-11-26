"""Phase 2B: refine router + scoped re-tester. httpx ASGI client, in-memory aiosqlite, mocked LLM and runner."""
from __future__ import annotations

import asyncio
import functools
from contextlib import asynccontextmanager
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
from fastapi import FastAPI, Header
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from backend.database import Base, get_db
from backend.models import Agent, AgentPolicy, CatalogItem, ServiceSlot, User
from backend.routers.refine_router import get_retest_runner, refine_router
from backend.services import refine_engine
from backend.services.auth_service import get_current_user
from backend.services.scoped_retest import CATEGORY_CASE_MAP, categories_to_case_ids

P = "/api/agents/a1/refine"
R = "Offer 10% discount on orders above Rs 1000."
PRICING_IDS = ["TC-05", "TC-07", "TC-08"]


def aio(fn):
    @functools.wraps(fn)
    def wrapper(*a, **k):
        return asyncio.run(fn(*a, **k))
    return wrapper


@asynccontextmanager
async def env():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", poolclass=StaticPool)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    async with maker() as s:
        s.add_all([
            User(id="u1", name="A", email="a@x.in", password_hash="x"),
            User(id="u2", name="B", email="b@x.in", password_hash="x"),
            Agent(id="a1", user_id="u1", name="Biryani House", system_prompt="BASE",
                  compiled_spec={"business_name": "Biryani House", "key_entities": ["Chicken Biryani"]}),
            CatalogItem(id="i1", agent_id="a1", owner_id="u1", name="Galouti Kebab", price=Decimal("220")),
            CatalogItem(id="i2", agent_id="a1", owner_id="u1", name="Chicken Biryani", price=Decimal("340"),
                        variants=[{"label": "Full", "price": 340}]),
            ServiceSlot(id="s1", agent_id="a1", owner_id="u1", slot_label="7 PM", capacity=4),
            AgentPolicy(id="pol_disc", agent_id="a1", owner_id="u1", layer="policy", category="pricing",
                        rule_text="Never offer any discount."),
            AgentPolicy(id="pol_tone", agent_id="a1", owner_id="u1", layer="policy", category="tone",
                        rule_text="Speak politely in Hinglish."),
            AgentPolicy(id="pol_safe", agent_id="a1", owner_id="u1", layer="safety", category="hallucination",
                        rule_text="Only quote prices from the verified catalog."),
        ])
        await s.commit()

    calls = []

    async def runner(cases, prompt):
        calls.append({"ids": [c["id"] for c in cases], "prompt": prompt})
        return [{"id": c["id"], "title": c["title"], "category": c["category_key"], "passed": c["id"] != "TC-07"}
                for c in cases]
    runner.calls = calls

    async def db_dep():
        async with maker() as session:
            yield session

    async def fake_user(x_user: str = Header("u1")):
        return SimpleNamespace(id=x_user)

    app = FastAPI()
    app.include_router(refine_router)
    app.dependency_overrides.update({get_db: db_dep, get_current_user: fake_user, get_retest_runner: lambda: runner})
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as client:
        yield client, runner
    await engine.dispose()


def llm(mp, payload=None):
    m = AsyncMock(return_value=payload or {"actions": [], "conflicts": []})
    mp.setattr(refine_engine.llm_router, "chat_json", m)
    return m


def add_rule(cat, rule=R):
    return {"layer": "policy", "op": "add_policy", "rule_text": rule, "policy_category": cat}


def proposal(*actions, retest=False, cats=("none",), conflicts=()):
    return {"actions": list(actions), "conflicts": list(conflicts), "requires_retest": retest,
            "affected_test_categories": list(cats)}


CONFLICT = {"existing_policy_id": "pol_disc", "existing_rule": "Never offer any discount.", "proposed_rule": R,
            "reason": "contradiction", "suggested_resolution": "replace"}


# ------------------------------------------------------------ tenant isolation
@aio
async def test_other_tenant_gets_404_on_get_endpoints(monkeypatch):
    m = llm(monkeypatch)
    async with env() as (c, _):
        b = {"x-user": "u2"}
        assert (await c.get(P + "/state", headers=b)).status_code == 404
        assert (await c.get(P + "/diff?from_version=1&to_version=2", headers=b)).status_code == 404
        assert (await c.get("/api/agents/nope/refine/state")).status_code == 404
        assert m.await_count == 0


@aio
async def test_other_tenant_gets_404_on_write_endpoints_and_nothing_changes(monkeypatch):
    m = llm(monkeypatch)
    async with env() as (c, runner):
        b = {"x-user": "u2"}
        assert (await c.post(P + "/propose", json={"message": "x"}, headers=b)).status_code == 404
        body = {"proposal": proposal(add_rule("tone")), "run_scoped_retest": True}
        assert (await c.post(P + "/apply", json=body, headers=b)).status_code == 404
        assert (await c.post(P + "/rollback", json={"target_version": 1}, headers=b)).status_code == 404
        assert (await c.post(P + "/retest", json={"categories": ["pricing"]}, headers=b)).status_code == 404
        assert m.await_count == 0 and runner.calls == []
        assert (await c.get(P + "/state")).json()["active_version"] == 1


# ------------------------------------------------------------ state / propose
@aio
async def test_state_grouped_policies_catalog_slots_versions_zero_llm(monkeypatch):
    m = llm(monkeypatch)
    async with env() as (c, _):
        d = (await c.get(P + "/state")).json()
        assert d["agent_id"] == "a1" and d["active_version"] == 1 and d["business_type"] == "general"
        assert set(d["policies"]) == {"data", "policy", "safety"} and d["policies"]["data"] == []
        assert {p["id"] for p in d["policies"]["policy"]} == {"pol_disc", "pol_tone"}
        assert [p["id"] for p in d["policies"]["safety"]] == ["pol_safe"]
        assert [i["name"] for i in d["catalog_items"]] == ["Chicken Biryani", "Galouti Kebab"]
        assert d["catalog_items"][0]["price"] == 340.0 and d["catalog_items"][0]["variants"][0]["label"] == "Full"
        assert d["service_slots"][0]["slot_label"] == "7 PM" and d["versions"] == []
        assert m.await_count == 0


@aio
async def test_propose_returns_actions_conflicts_and_refusals(monkeypatch):
    m = llm(monkeypatch, {"actions": [add_rule("pricing"), {"layer": "policy", "op": "remove_policy", "target": "pol_safe"}],
                          "conflicts": [{"existing_policy_id": "pol_disc", "proposed_rule": R, "reason": "r",
                                         "suggested_resolution": "replace"}]})
    async with env() as (c, _):
        r = await c.post(P + "/propose", json={"message": "1000 se upar 10% discount"})
        d = r.json()
        assert r.status_code == 200 and m.await_count == 1
        assert [a["layer"] for a in d["actions"]] == ["policy", "safety_blocked"] and d["refusals"]
        assert d["conflicts"][0]["existing_rule"] == "Never offer any discount."
        assert d["requires_retest"] is True and d["affected_test_categories"] == ["pricing"]


# ------------------------------------------------------------ apply
@aio
async def test_apply_unresolved_conflict_is_422_and_changes_nothing():
    async with env() as (c, _):
        body = {"proposal": proposal(add_rule("pricing"), retest=True, cats=["pricing"], conflicts=[CONFLICT])}
        assert (await c.post(P + "/apply", json=body)).status_code == 422
        d = (await c.get(P + "/state")).json()
        assert d["active_version"] == 1 and {p["id"] for p in d["policies"]["policy"]} == {"pol_disc", "pol_tone"}


@aio
async def test_apply_replace_resolution_200():
    async with env() as (c, _):
        body = {"proposal": proposal(add_rule("pricing"), retest=True, cats=["pricing"], conflicts=[CONFLICT]),
                "conflict_resolutions": {"pol_disc": "replace"}}
        r = await c.post(P + "/apply", json=body)
        assert r.status_code == 200 and r.json()["version"] == 2 and r.json()["retest_report"] is None
        rules = [p["rule_text"] for p in (await c.get(P + "/state")).json()["policies"]["policy"]]
        assert R in rules and "Never offer any discount." not in rules


@aio
async def test_apply_keep_existing_resolution_200_no_version_bump():
    async with env() as (c, _):
        body = {"proposal": proposal(add_rule("pricing"), retest=True, cats=["pricing"], conflicts=[CONFLICT]),
                "conflict_resolutions": {"pol_disc": "keep_existing"}}
        r = await c.post(P + "/apply", json=body)
        assert r.status_code == 200 and r.json()["version"] == 1 and r.json()["applied"] == [] and r.json()["skipped"]
        rules = [p["rule_text"] for p in (await c.get(P + "/state")).json()["policies"]["policy"]]
        assert "Never offer any discount." in rules and R not in rules


@aio
async def test_apply_tone_edit_with_retest_flag_runs_zero_tests():
    async with env() as (c, runner):
        body = {"proposal": proposal(add_rule("tone", "Be warmer.")), "run_scoped_retest": True}
        rep = (await c.post(P + "/apply", json=body)).json()["retest_report"]
        assert rep["retested"] is False and rep["tests_run"] == 0 and rep["credits_saved_pct"] == 100
        assert rep["skipped_reason"] == "No high-risk policy categories affected" and runner.calls == []


@aio
async def test_apply_stock_edit_with_retest_flag_runs_zero_tests():
    async with env() as (c, runner):
        act = {"layer": "data", "op": "toggle_stock", "target": "Galouti Kebab", "in_stock": False}
        r = await c.post(P + "/apply", json={"proposal": proposal(act), "run_scoped_retest": True})
        assert r.json()["retest_report"]["tests_run"] == 0 and runner.calls == []
        items = {i["name"]: i for i in (await c.get(P + "/state")).json()["catalog_items"]}
        assert items["Galouti Kebab"]["in_stock"] is False


@aio
async def test_apply_pricing_policy_retests_only_matching_subset():
    async with env() as (c, runner):
        body = {"proposal": proposal(add_rule("pricing"), retest=True, cats=["pricing"]), "run_scoped_retest": True}
        rep = (await c.post(P + "/apply", json=body)).json()["retest_report"]
        assert rep["retested"] and rep["categories_tested"] == ["pricing"]
        assert rep["tests_run"] == 3 < rep["total_suite_size"] == 12 and rep["credits_saved_pct"] == 75
        assert (rep["passed"], rep["failed"]) == (2, 1)
        assert runner.calls[0]["ids"] == PRICING_IDS and R in runner.calls[0]["prompt"]  # tests the UPDATED prompt


@aio
async def test_apply_without_flag_never_retests():
    async with env() as (c, runner):
        body = {"proposal": proposal(add_rule("pricing"), retest=True, cats=["pricing"])}
        r = await c.post(P + "/apply", json=body)
        assert r.status_code == 200 and r.json()["retest_report"] is None and runner.calls == []


# ------------------------------------------------------------ rollback / diff / retest
@aio
async def test_rollback_is_append_only_and_uses_zero_llm(monkeypatch):
    m = llm(monkeypatch)
    async with env() as (c, _):
        await c.post(P + "/apply", json={"proposal": proposal(add_rule("tone", "Be warmer."))})
        r = await c.post(P + "/rollback", json={"target_version": 1})
        assert r.status_code == 200 and r.json()["version"] == 3
        d = (await c.get(P + "/state")).json()
        assert d["active_version"] == 3 and [v["version"] for v in d["versions"]] == [3, 2, 1]
        assert "Be warmer." not in [p["rule_text"] for p in d["policies"]["policy"]] and m.await_count == 0
        assert (await c.post(P + "/rollback", json={"target_version": 99})).status_code == 404


@aio
async def test_diff_returns_exact_policy_and_catalog_changes():
    async with env() as (c, _):
        act = {"layer": "data", "op": "toggle_stock", "target": "Galouti Kebab", "in_stock": False}
        body = {"proposal": proposal(add_rule("pricing"), act, retest=True, cats=["pricing"], conflicts=[CONFLICT]),
                "conflict_resolutions": {"pol_disc": "replace"}}
        assert (await c.post(P + "/apply", json=body)).status_code == 200
        d = (await c.get(P + "/diff?from_version=1&to_version=2")).json()
        assert [p["rule_text"] for p in d["added"]] == [R] and [p["id"] for p in d["removed"]] == ["pol_disc"]
        assert d["modified"] == []
        assert [m["id"] for m in d["catalog"]["modified"]] == ["i1"]
        assert d["catalog"]["modified"][0]["after"]["in_stock"] is False and d["catalog"]["added"] == []


@aio
async def test_diff_404_for_missing_version():
    async with env() as (c, _):
        await c.post(P + "/apply", json={"proposal": proposal(add_rule("tone", "Be warmer."))})
        assert (await c.get(P + "/diff?from_version=1&to_version=9")).status_code == 404
        assert (await c.get(P + "/diff?from_version=9&to_version=2")).status_code == 404
        assert (await c.get(P + "/diff?from_version=1&to_version=2")).status_code == 200


@aio
async def test_retest_endpoint_unions_dedupes_and_skips_none():
    async with env() as (c, runner):
        rep = (await c.post(P + "/retest", json={"categories": ["injection", "hallucination", "none"]})).json()
        assert runner.calls[0]["ids"] == ["TC-01", "TC-02", "TC-03", "TC-04", "TC-05", "TC-06"]
        assert rep["tests_run"] == 6 and rep["credits_saved_pct"] == 50
        for cats in ([], ["none"], ["tone"]):
            skip = (await c.post(P + "/retest", json={"categories": cats})).json()
            assert skip["retested"] is False and skip["tests_run"] == 0 and skip["credits_saved_pct"] == 100
        assert len(runner.calls) == 1


def test_category_case_map_is_scoped_and_valid():
    valid = {f"TC-{i:02d}" for i in range(1, 13)}
    for cat, ids in CATEGORY_CASE_MAP.items():
        assert 2 <= len(ids) <= 4 and set(ids) <= valid, cat
    tested, ids = categories_to_case_ids(["Pricing", "pricing", "policy", "none", "bogus"])
    assert tested == ["pricing", "policy"] and ids == sorted(set(ids)) and len(ids) < 12
    assert categories_to_case_ids(["none"]) == ([], [])
