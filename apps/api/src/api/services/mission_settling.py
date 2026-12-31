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
from dataclasses import dataclass, replace
from typing import Any

from fastapi import FastAPI

from api.db.session import current_tenant_org_id
from api.services.accepted_turns import AcceptedTurnStore
from api.services.live.records import LiveRunStore
from api.services.metrics import session_locks_of
from api.services.mission_alerts import RunFailure
from api.services.mission_delayed import retry_id_of, start_retry_at
from api.services.mission_delivery import complete_run, mission_store, settle_failure
from api.services.mission_records import START_FAILED, STARTING_KEY, RunStore
from api.services.mission_sessions import drop_unused_session
from api.services.queued_messages import turn_running
from api.services.waits import get_wait_store
from specifications.interfaces.automation import Mission, MissionRun
from specifications.interfaces.turn_marks import latest_turn

logger = logging.getLogger(__name__)

# A run this young is its own turn's to complete.
SETTLE_AFTER_SECONDS = 30
# Longer than preparing a run ever takes (its repository is brought up to date, a check opened).
START_SECONDS = 600
_background: set[asyncio.Task[None]] = set()


async def _still_working(app: FastAPI, org_id: str, session_id: str) -> bool:
    """Whether the session runs a turn, or something will start one: a wait, a kept message."""
    state = app.state
    locks = session_locks_of(state)
    if locks is not None and locks.is_locked(session_id):
        return True
    db_mgr = getattr(state, "db_manager", None)
    waits = getattr(state, "wait_store", None) or get_wait_store(db_mgr)
    return bool(
        await waits.list_active_waits(session_id, org_id)
        or await AcceptedTurnStore(db_mgr).has_work(org_id, session_id)
        or await turn_running(state.session_store, state.orchestrator, db_mgr, org_id, session_id)
    )


async def _being_resumed(app: FastAPI, run: MissionRun) -> bool:
    """Whether a paused run's caller came back and its next turn is about to be accepted. The turn
    the pause stopped may say that it ended only now: it is not the end of the run."""
    live = await LiveRunStore(getattr(app.state, "db_manager", None)).get(run.org_id, run.id)
    if live is None or time.time() - live.changed_at > SETTLE_AFTER_SECONDS:
        return False
    record = await app.state.session_store.get_session(
        run.session_id, run.org_id, include_history=False
    )
    turn = latest_turn(record) if record is not None else None
    # Stopped before the caller came back.
    return turn is not None and turn.ended == "cancelled" and turn.ended_at <= live.changed_at


async def _complete_if_over(app: FastAPI, org_id: str, run_id: str) -> None:
    token = current_tenant_org_id.set(org_id)
    try:
        runs = RunStore(getattr(app.state, "db_manager", None))
        found = await runs.get(org_id, run_id)
        if found is None or found[0].status != "running":
            return
        if STARTING_KEY in found[1]:
            await _start_again_if_lost(app, *found)
            return
        # In this order: the turn that starts in between is then seen at work.
        if await _being_resumed(app, found[0]) or await _still_working(
            app, org_id, found[0].session_id
        ):
            return
        if await runs.claim_end(org_id, run_id):
            await complete_run(app, org_id, run_id)
    except Exception:
        logger.exception("Mission run %s could not be settled", run_id)
    finally:
        current_tenant_org_id.reset(token)


@dataclass(frozen=True)
class StartFailure:
    """Why a run could not start and, when the platform tries again, as which run and when."""

    error: str
    retry_id: str = ""
    starts_at: int | None = None


async def start_failed(
    app: FastAPI, mission: Mission | None, run: MissionRun, item: dict[str, Any], err: Exception
) -> StartFailure:
    """End a run that could not start, with the reason."""
    error = f"The run could not start: {_first_line(err)}"
    if await drop_unused_session(app, run):
        run = replace(run, session_id="")
    starts_at = start_retry_at(item)
    failure = RunFailure(error, START_FAILED, starts_at)
    if await settle_failure(app, mission, run, item, failure) != "postponed":
        return StartFailure(error)
    return StartFailure(error, retry_id_of(run.id), starts_at)


def _first_line(err: Exception) -> str:
    """The next lines of a database's error quote the statement and its values."""
    lines = str(err).strip().splitlines()
    return f"{type(err).__name__}: {lines[0]}"[:300] if lines else type(err).__name__


async def _start_again_if_lost(app: FastAPI, run: MissionRun, item: dict[str, Any]) -> None:
    """A run still marked as starting long after: the server that prepared it stopped."""
    if time.time() - run.started_at < START_SECONDS:
        return
    if await RunStore(getattr(app.state, "db_manager", None)).claim_end(run.org_id, run.id):
        mission = await mission_store(app).get(run.org_id, run.mission_id)
        await start_failed(app, mission, run, item, RuntimeError("the server stopped meanwhile"))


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
