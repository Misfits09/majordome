"""Deleting a session with everything derived from it: its workspace, transcript and caches."""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

from agent_core.tools.offload import forget_session_offloads

from api.services.queued_messages import turn_running
from api.services.waits import get_wait_store
from api.turns.stop import withdraw_what_follows
from specifications.interfaces.sandbox import SandboxDriverProtocol
from specifications.interfaces.session import (
    KEPT_SANDBOXES_KEY,
    SessionRecord,
    SessionStoreProtocol,
)

logger = logging.getLogger(__name__)

# How long a deletion waits for the session's turn to end.
STOPPING_SECONDS = 15.0


async def destroy_workspaces(driver: SandboxDriverProtocol, record: SessionRecord) -> None:
    """Delete the session's workspace and those its subagents left with work in them."""
    metadata = record.metadata if isinstance(record.metadata, dict) else {}
    for sandbox_id in metadata.get(KEPT_SANDBOXES_KEY) or []:
        try:
            await driver.destroy_workspace(str(sandbox_id))
        except Exception as err:
            logger.warning("Could not delete the subagent sandbox %s: %s", sandbox_id, err)
    await driver.destroy_workspace(record.session_id)


async def _stop_its_work(state: Any, record: SessionRecord) -> None:
    """Stop everything that works for the session, on every replica, and wait for its turn to be
    over: what went on would write to a workspace, and open one again, that nobody can see."""
    orchestrator = getattr(state, "orchestrator", None)
    if orchestrator is None:
        return
    org_id, session_id = record.tenant_org_id, record.session_id
    db_mgr = getattr(state, "db_manager", None)
    try:
        await withdraw_what_follows(
            db_mgr=db_mgr,
            orchestrator=orchestrator,
            event_bus=state.event_bus,
            waits=getattr(state, "wait_store", None) or get_wait_store(db_mgr),
            org_id=org_id,
            session_id=session_id,
        )
        await orchestrator.cancel_turn(session_id)
        await orchestrator.subagent_runner.cancel_session(session_id)
        deadline = time.monotonic() + STOPPING_SECONDS
        while await turn_running(state.session_store, orchestrator, db_mgr, org_id, session_id):
            if time.monotonic() > deadline:
                logger.warning("Session %s is deleted before its turn has stopped", session_id)
                return
            await asyncio.sleep(0.1)
    except Exception:
        logger.exception("The work of deleted session %s could not be stopped", session_id)


async def purge_session(state: Any, record: SessionRecord) -> bool:
    """Delete one session with its sandbox workspace, transcript and cached derivatives.

    ``state`` is the API application's state (``app.state``), which holds the collaborators.
    """
    store: SessionStoreProtocol = state.session_store
    driver: SandboxDriverProtocol | None = getattr(state, "sandbox_driver", None)
    session_id = record.session_id
    await _stop_its_work(state, record)
    # A coding CLI kept warm between turns, on any replica: nothing else would stop it soon.
    if (orchestrator := getattr(state, "orchestrator", None)) is not None:
        await orchestrator.forget_conversation(session_id)
    if driver:
        try:
            await destroy_workspaces(driver, record)
        except Exception as err:
            logger.warning("Error destroying workspace for deleted session %s: %s", session_id, err)

    # Release the session's cached semantic index: the workspace it described is gone,
    # and holding it would keep derived data alive for a session that no longer exists.
    code_index_cache = getattr(state, "code_index_cache", None)
    if code_index_cache is not None:
        code_index_cache.invalidate(session_id)
    forget_session_offloads(session_id)

    # Drop the replay history and sequence counter for the deleted session.
    event_bus = getattr(state, "event_bus", None)
    if event_bus is not None and hasattr(event_bus, "evict"):
        event_bus.evict(session_id)

    transcripts = getattr(state, "transcript_store", None)
    if transcripts is not None:
        await transcripts.delete(session_id, record.tenant_org_id)

    return await store.delete_session(session_id, tenant_org_id=record.tenant_org_id)
