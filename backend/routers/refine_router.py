"""
Chat-to-Refine API (Task 2B). Wire with ONE line in main.py:  app.include_router(refine_router)

Every endpoint first resolves the agent scoped to the caller (Agent.user_id == current_user.id) and returns 404
for missing OR foreign agents, so tenants can't probe each other. Only /propose (1 call) and /retest, /apply with
run_scoped_retest=true can touch an LLM; /state, /rollback and /diff never do.
"""
from __future__ import annotations

import logging
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.database import get_db
from backend.models import Agent, AgentPolicy, AgentVersion, CatalogItem, ServiceSlot, User
from backend.services import refine_engine
from backend.services.auth_service import get_current_user
from backend.services.llm_router import LLMRouterError
from backend.services.refine_engine import ApplyResult, RefineProposal, compute_version_diff
from backend.services.scoped_retest import Runner, ScopedRetestReport, run_scoped_retest

logger = logging.getLogger("voxera.refine_router")
router = APIRouter(prefix="/api/agents/{agent_id}/refine", tags=["refine"])
refine_router = router  # `from backend.routers.refine_router import refine_router`


# ---------------------------------------------------------------- schemas
class ProposeBody(BaseModel):
    message: str = Field(min_length=1, max_length=2000)


class ApplyBody(BaseModel):
    proposal: RefineProposal
    conflict_resolutions: Optional[Dict[str, str]] = None   # {existing_policy_id: "replace" | "keep_existing"}
    run_scoped_retest: bool = False


class ApplyResponse(ApplyResult):
    retest_report: Optional[ScopedRetestReport] = None
    retest_error: Optional[str] = None


class RollbackBody(BaseModel):
    target_version: int = Field(ge=1)


class RetestBody(BaseModel):
    categories: List[str] = Field(default_factory=list)


# ---------------------------------------------------------------- deps / helpers
async def get_retest_runner() -> Optional[Runner]:
    """None -> real combat runner. Tests override this dependency with a mock (0 live LLM calls)."""
    return None


async def _owned_agent(db: AsyncSession, agent_id: str, user: User) -> Agent:
    agent = (await db.execute(select(Agent).where(Agent.id == agent_id, Agent.user_id == user.id))).scalar_one_or_none()
    if agent is None:
        raise HTTPException(status_code=404, detail="Agent not found")
    return agent


def _engine_error(exc: Exception) -> HTTPException:
    if isinstance(exc, LookupError):
        return HTTPException(status_code=404, detail=str(exc.args[0]) if exc.args else "Not found")
    if isinstance(exc, ValueError):
        return HTTPException(status_code=422, detail=str(exc))
    return HTTPException(status_code=500, detail="Refinement failed")


def _llm_unavailable(exc: Exception) -> HTTPException:
    logger.warning("refine LLM/runner failure: %s", type(exc).__name__)
    return HTTPException(status_code=503, detail="AI provider unavailable, please retry")


# ---------------------------------------------------------------- endpoints
@router.get("/state")
async def get_state(agent_id: str, db: AsyncSession = Depends(get_db), user: User = Depends(get_current_user)) -> Dict[str, Any]:
    agent = await _owned_agent(db, agent_id, user)
    scope = lambda m: (m.agent_id == agent_id, m.owner_id == user.id)  # noqa: E731
    policies = (await db.execute(select(AgentPolicy).where(*scope(AgentPolicy), AgentPolicy.is_active.is_(True))
                                 .order_by(AgentPolicy.priority.desc(), AgentPolicy.created_at))).scalars().all()
    grouped: Dict[str, List[Dict[str, Any]]] = {"data": [], "policy": [], "safety": []}
    for p in policies:
        grouped.setdefault(p.layer, []).append({"id": p.id, "layer": p.layer, "category": p.category,
                                                "rule_text": p.rule_text, "priority": p.priority, "version": p.version})
    items = (await db.execute(select(CatalogItem).where(*scope(CatalogItem)).order_by(CatalogItem.name))).scalars().all()
    slots = (await db.execute(select(ServiceSlot).where(*scope(ServiceSlot)).order_by(ServiceSlot.slot_label))).scalars().all()
    versions = (await db.execute(select(AgentVersion).where(*scope(AgentVersion))
                                 .order_by(AgentVersion.version.desc()))).scalars().all()
    return {
        "agent_id": agent.id,
        "active_version": agent.active_version,
        "business_type": agent.business_type,
        "policies": grouped,
        "catalog_items": [{"id": i.id, "name": i.name, "category": i.category, "price": float(i.price),
                           "in_stock": bool(i.in_stock), "variants": list(i.variants or [])} for i in items],
        "service_slots": [{"id": s.id, "slot_label": s.slot_label, "capacity": s.capacity,
                           "booked_count": s.booked_count, "is_active": bool(s.is_active)} for s in slots],
        "versions": [{"version": v.version, "change_summary": v.change_summary,
                      "created_at": v.created_at.isoformat() if v.created_at else None} for v in versions],
    }


@router.post("/propose", response_model=RefineProposal)
async def propose(agent_id: str, body: ProposeBody, db: AsyncSession = Depends(get_db),
                  user: User = Depends(get_current_user)) -> RefineProposal:
    await _owned_agent(db, agent_id, user)
    try:
        return await refine_engine.propose_refinement(db, agent_id, user.id, body.message)
    except LLMRouterError as exc:
        raise _llm_unavailable(exc)
    except (LookupError, ValueError) as exc:
        raise _engine_error(exc)


@router.post("/apply", response_model=ApplyResponse)
async def apply(agent_id: str, body: ApplyBody, db: AsyncSession = Depends(get_db),
                user: User = Depends(get_current_user), runner: Optional[Runner] = Depends(get_retest_runner)) -> ApplyResponse:
    await _owned_agent(db, agent_id, user)
    try:
        result = await refine_engine.apply_refinement(db, agent_id, user.id, body.proposal, body.conflict_resolutions)
    except (LookupError, ValueError) as exc:
        raise _engine_error(exc)
    out = ApplyResponse(**result.model_dump())
    if body.run_scoped_retest and result.applied:
        # requires_retest=False -> ["none"] -> immediate 0-call report (credits_saved_pct=100)
        cats = body.proposal.affected_test_categories if body.proposal.requires_retest else ["none"]
        try:  # the change is already committed; a failed re-test must not turn that into an error
            out.retest_report = await run_scoped_retest(db, agent_id, user.id, cats, runner)
        except Exception as exc:  # noqa: BLE001
            logger.warning("scoped retest failed after apply: %s", type(exc).__name__)
            out.retest_error = f"Re-test could not complete ({type(exc).__name__}); the change was applied."
    return out


@router.post("/rollback", response_model=ApplyResult)
async def rollback(agent_id: str, body: RollbackBody, db: AsyncSession = Depends(get_db),
                   user: User = Depends(get_current_user)) -> ApplyResult:
    await _owned_agent(db, agent_id, user)
    try:
        return await refine_engine.rollback_to_version(db, agent_id, user.id, body.target_version)
    except (LookupError, ValueError) as exc:
        raise _engine_error(exc)


@router.get("/diff")
async def diff(agent_id: str, from_version: int = Query(ge=1), to_version: int = Query(ge=1),
               db: AsyncSession = Depends(get_db), user: User = Depends(get_current_user)) -> Dict[str, Any]:
    await _owned_agent(db, agent_id, user)
    snaps = []
    for v in (from_version, to_version):
        row = (await db.execute(select(AgentVersion).where(
            AgentVersion.agent_id == agent_id, AgentVersion.owner_id == user.id, AgentVersion.version == v)
        )).scalar_one_or_none()
        if row is None:
            raise HTTPException(status_code=404, detail=f"Version {v} not found")
        snaps.append(row.snapshot_json or {})
    return compute_version_diff(snaps[0], snaps[1])


@router.post("/retest", response_model=ScopedRetestReport)
async def retest(agent_id: str, body: RetestBody, db: AsyncSession = Depends(get_db),
                 user: User = Depends(get_current_user), runner: Optional[Runner] = Depends(get_retest_runner)) -> ScopedRetestReport:
    await _owned_agent(db, agent_id, user)
    try:
        return await run_scoped_retest(db, agent_id, user.id, body.categories, runner)
    except LookupError as exc:
        raise _engine_error(exc)
    except Exception as exc:  # noqa: BLE001
        raise _llm_unavailable(exc)
