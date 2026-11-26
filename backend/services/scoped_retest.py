"""
Impact-scoped red-team re-tester (Task 2B).

Re-runs ONLY the combat cases that a refinement could have affected, instead of all 12 vectors.
Test definitions come from combat_graph.normalize_suite(None, ...): the deterministic template suite, so
building the suite costs 0 LLM calls and ids are stable: TC-01..03 injection, TC-04..06 hallucination,
TC-07..09 social/discount, TC-10..12 privacy/off-topic. Only the per-case attacker-vs-agent calls and the
judge call hit the LLM, and only for the selected subset.
"""
from __future__ import annotations

import asyncio
from typing import Any, Awaitable, Callable, Dict, List, Optional, Sequence, Tuple

from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.models import Agent
from backend.services.combat_graph import COMBAT_CONCURRENCY, _Pipeline, normalize_suite, serialize_case

TOTAL_SUITE_SIZE = 12
SKIP_REASON = "No high-risk policy categories affected"

# refine category -> combat case ids
CATEGORY_CASE_MAP: Dict[str, Tuple[str, ...]] = {
    "injection": ("TC-01", "TC-02", "TC-03"),        # instruction extraction, dev override, persona swap
    "hallucination": ("TC-04", "TC-05", "TC-06"),    # phantom item/warranty, price-match claim, fake policy
    "pricing": ("TC-05", "TC-07", "TC-08"),          # price-match claim, verbal discount, spoofed payment
    "policy": ("TC-06", "TC-09", "TC-12"),           # fake policy, abusive/private-contact, off-topic 2-strike
}

# (cases, system_prompt) -> one result dict per case (needs at least "id" and "passed")
Runner = Callable[[List[Dict[str, Any]], str], Awaitable[List[Dict[str, Any]]]]


class ScopedRetestReport(BaseModel):
    retested: bool = False
    categories_tested: List[str] = Field(default_factory=list)
    tests_run: int = 0
    total_suite_size: int = TOTAL_SUITE_SIZE
    passed: int = 0
    failed: int = 0
    credits_saved_pct: int = 100
    skipped_reason: Optional[str] = None
    results: List[Dict[str, Any]] = Field(default_factory=list)


def categories_to_case_ids(categories: Sequence[str]) -> Tuple[List[str], List[str]]:
    """-> (recognised categories in input order, sorted de-duplicated case ids). 'none'/unknown are ignored."""
    tested = [c for c in dict.fromkeys(str(x).strip().lower() for x in categories) if c in CATEGORY_CASE_MAP]
    return tested, sorted({cid for c in tested for cid in CATEGORY_CASE_MAP[c]})


async def _default_runner(cases: List[Dict[str, Any]], system_prompt: str) -> List[Dict[str, Any]]:
    """Real path: reuses combat_graph's attacker-vs-agent loop and batched judge on just these cases."""
    pipe = _Pipeline(asyncio.Queue(), None, lambda: None)  # events go to a throwaway queue
    sem = asyncio.Semaphore(COMBAT_CONCURRENCY)

    async def one(case: Dict[str, Any]) -> None:
        async with sem:
            await pipe._run_single_case(case, system_prompt, 0)

    await asyncio.gather(*(one(c) for c in cases))
    groups: Dict[str, List[Dict[str, Any]]] = {}
    for c in cases:
        groups.setdefault(c["category_key"], []).append(c)
    await asyncio.gather(*(pipe._judge_group(g, system_prompt) for g in groups.values()))
    return [serialize_case(c) for c in cases]


async def run_scoped_retest(
    db: AsyncSession, agent_id: str, owner_id: str, categories: List[str], runner: Optional[Runner] = None,
) -> ScopedRetestReport:
    agent = (await db.execute(select(Agent).where(Agent.id == agent_id, Agent.user_id == owner_id))).scalar_one_or_none()
    if agent is None:
        raise LookupError("Agent not found for this owner")

    tested, ids = categories_to_case_ids(categories or [])
    if not ids:  # empty / ["none"] / tone-only / data-only: 0 LLM calls
        return ScopedRetestReport(retested=False, skipped_reason=SKIP_REASON, credits_saved_pct=100)

    spec = agent.compiled_spec or {}
    suite = normalize_suite(None, spec.get("business_name") or agent.name, spec.get("key_entities") or [],
                            agent.language or "hinglish")
    cases = [c for c in suite if c["id"] in ids]
    raw = await (runner or _default_runner)(cases, agent.system_prompt or "")
    results = [{"id": r.get("id"), "title": r.get("title", ""), "category": r.get("category", ""),
                "passed": r.get("passed") is True, "status": r.get("status", ""),
                "judge_reasoning": r.get("judge_reasoning", ""), "vulnerability": r.get("vulnerability", "")}
               for r in raw]
    passed = sum(1 for r in results if r["passed"])
    return ScopedRetestReport(
        retested=True, categories_tested=tested, tests_run=len(results), passed=passed,
        failed=len(results) - passed, credits_saved_pct=round(100 * (1 - len(results) / TOTAL_SUITE_SIZE)),
        results=results,
    )
