"""When a mission run is over: once its session has nothing left to do, not at its first pause.

A run's turn may end waiting for CI, or be cut off by a restart and resumed; the result comes
with a later turn. A run whose turn ended for good is completed at once (``run_turn_ended``);
the others are completed by the sweep, which also finds the runs of a server that stopped.
``RunStore.claim_end`` gives each run's completion to one of them.
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

from fastapi import FastAPI

from api.db.session import current_tenant_org_id
from api.services.accepted_turns import AcceptedTurnStore
from api.services.live.records import LiveRunStore
from api.services.mission_delivery import complete_run
from api.services.mission_records import RunStore
from api.services.queued_messages import turn_running
from api.services.waits import get_wait_store

logger = logging.getLogger(__name__)

# A run this young is its own turn's to complete.
SETTLE_AFTER_SECONDS = 30
_background: set[asyncio.Task[None]] = set()


async def _still_working(app: FastAPI, org_id: str, session_id: str) -> bool:
    """Whether the session runs a turn, or something will start one: a wait, a kept message."""
    state = app.state
    locks = getattr(state, "session_write_locks", None)
    if locks is not None and locks.is_locked(session_id):
        return True
    db_mgr = getattr(state, "db_manager", None)
    waits = getattr(state, "wait_store", None) or get_wait_store(db_mgr)
    return bool(
        await waits.list_active_waits(session_id, org_id)
        or await AcceptedTurnStore(db_mgr).has_work(org_id, session_id)
        or await turn_running(state.session_store, state.orchestrator, db_mgr, org_id, session_id)
    )


async def _complete_if_over(app: FastAPI, org_id: str, run_id: str) -> None:
    token = current_tenant_org_id.set(org_id)
    try:
        runs = RunStore(getattr(app.state, "db_manager", None))
        found = await runs.get(org_id, run_id)
        if found is None or found[0].status != "running":
            return
        if await _still_working(app, org_id, found[0].session_id):
            return
        if await runs.claim_end(org_id, run_id):
            await complete_run(app, org_id, run_id)
    except Exception:
        logger.exception("Mission run %s could not be settled", run_id)
    finally:
        current_tenant_org_id.reset(token)


def run_turn_ended(app: FastAPI, org_id: str, run_id: str) -> None:
    """Complete the run unless its session goes on (called when the run's turn task ends)."""
    task = asyncio.create_task(_complete_if_over(app, org_id, run_id))
    _background.add(task)
    task.add_done_callback(_background.discard)


async def settle_ended_runs(app: FastAPI, admin_db: Any) -> None:
    """Complete the runs that went on after their first turn, or whose server stopped."""
    store = RunStore(getattr(app.state, "db_manager", None))
    live = LiveRunStore(getattr(app.state, "db_manager", None))
    for org_id, run_id in await store.unfinished(admin_db, SETTLE_AFTER_SECONDS):
        # A paused run that was just resumed runs again a moment before its turn does.
        resumed = await live.get(org_id, run_id)
        if resumed is None or time.time() - resumed.changed_at > SETTLE_AFTER_SECONDS:
            await _complete_if_over(app, org_id, run_id)
