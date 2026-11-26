"""
Phase 1B: post-compile catalog extraction hook. Called after an agent is built/saved.

`extract_and_persist_catalog(agent_id)` NEVER raises (extraction problems must not fail an agent build),
skips agents without an owner (catalog tables require owner_id), and invalidates the RAM catalog cache.
"""
from __future__ import annotations

import logging
from typing import Dict, Optional

from sqlalchemy import select

from backend.database import async_session_factory
from backend.models import Agent, ServiceSlot
from backend.services import catalog_cache
from backend.services.catalog_extractor import extract_catalog_spec, persist_extracted_catalog

logger = logging.getLogger("voxera.catalog_build_hook")


async def extract_and_persist_catalog(agent_id: str) -> Optional[Dict[str, int]]:
    try:
        async with async_session_factory() as db:
            agent = (await db.execute(select(Agent).where(Agent.id == agent_id))).scalar_one_or_none()
            if agent is None or agent.is_demo:
                return None
            if not agent.user_id:
                logger.info("Skipping catalog extraction for ownerless agent %s", agent_id)
                return None

            owner_id = agent.user_id
            hint = agent.business_type if agent.business_type in ("order", "appointment") else None
            spec = await extract_catalog_spec(agent.raw_requirements or "", agent.catalog_text or "",
                                              business_type_hint=hint)

            # persist_extracted_catalog upserts items but blindly inserts slots: dedupe on rebuild.
            if spec.service_slots:
                have = {r for r in (await db.execute(
                    select(ServiceSlot.slot_label).where(ServiceSlot.agent_id == agent_id))).scalars().all()}
                spec.service_slots = [s for s in spec.service_slots if s.slot_label not in have]

            counts = await persist_extracted_catalog(db, agent_id, owner_id, spec)
        catalog_cache.invalidate_agent(agent_id)
        logger.info("Catalog extracted for agent %s: %s (business_type=%s)", agent_id, counts, spec.business_type)
        return counts
    except Exception:  # noqa: BLE001
        logger.exception("Catalog extraction failed for agent %s (build is unaffected)", agent_id)
        return None
