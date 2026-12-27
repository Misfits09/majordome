"""A session's background subagents, as its person sees them: which still run, and Cancel all."""

from __future__ import annotations

import logging
from typing import Any

from agent_core.subagent_background import cancelled_run

from api.services.subagent_runs import get_subagent_run_store
from specifications.interfaces.agent import SubagentRunRecord

logger = logging.getLogger(__name__)


async def running_subagents(db_mgr: Any, org_id: str, session_id: str) -> list[SubagentRunRecord]:
    return await get_subagent_run_store(db_mgr).list_active(org_id, session_id)


async def cancel_running_subagents(state: Any, org_id: str, session_id: str) -> list[str]:
    """Stop every background subagent of the session, on whichever replica runs it; the ids."""
    db_mgr = getattr(state, "db_manager", None)
    store = get_subagent_run_store(db_mgr)
    asked = [run.subagent_id for run in await store.list_active(org_id, session_id)]
    await state.orchestrator.subagent_runner.cancel_session(session_id)
    # What is still active runs elsewhere: recorded first, so it stops even if the relay is lost.
    for run in await store.list_active(org_id, session_id):
        await store.save_run(cancelled_run(run))
    relay = state.orchestrator.cluster_relay
    if relay is not None:
        try:
            await relay.broadcast_cancel_subagents(session_id)
        except Exception:
            logger.warning("Could not tell the peers to cancel subagents", exc_info=True)
    return asked
