"""The session a mission run works in: handed from run to run, stopped, or dropped when the run
never began."""

from __future__ import annotations

import logging
from typing import Any

from fastapi import FastAPI

from api.services.mission_records import RUN_ID_KEY, RunStore
from api.services.session_purge import purge_session
from api.services.waits import get_wait_store
from api.turns.stop import withdraw_what_follows
from specifications.interfaces.automation import MissionRun
from specifications.interfaces.session import SessionRecord

logger = logging.getLogger(__name__)

# The runs newer ones took over from (session metadata): one that was still starting then must not
# point the session back at itself.
REPLACED_KEY = "mission_replaced_runs"
MAX_REPLACED_KEPT = 20


def metadata_of(record: SessionRecord | None) -> dict[str, Any]:
    return record.metadata if record is not None and isinstance(record.metadata, dict) else {}


def note_replaced(known: dict[str, Any], run_ids: tuple[str, ...]) -> None:
    if run_ids:
        known[REPLACED_KEY] = [*known.get(REPLACED_KEY, []), *run_ids][-MAX_REPLACED_KEPT:]


async def stop_session(app: FastAPI, org_id: str, session_id: str) -> None:
    """Stop the session's turn, wherever it runs, and whatever would start another."""
    state = app.state
    db_mgr = getattr(state, "db_manager", None)
    await withdraw_what_follows(
        db_mgr=db_mgr,
        orchestrator=state.orchestrator,
        event_bus=state.event_bus,
        waits=getattr(state, "wait_store", None) or get_wait_store(db_mgr),
        org_id=org_id,
        session_id=session_id,
    )
    await state.orchestrator.cancel_turn(session_id)


async def stop_run(app: FastAPI, run: MissionRun) -> None:
    """Stop the run's work; a session that works for another run by now is left alone."""
    record = await app.state.session_store.get_session(
        run.session_id, run.org_id, include_history=False
    )
    if metadata_of(record).get(RUN_ID_KEY) == run.id:
        await stop_session(app, run.org_id, run.session_id)


async def drop_unused_session(app: FastAPI, run: MissionRun) -> bool:
    """Delete the session of a run that could not start, when nothing was ever said in it; whether
    the run is left without one."""
    sessions = app.state.session_store
    record = await sessions.get_session(run.session_id, run.org_id)
    if record is not None:
        if record.conversation_history or metadata_of(record).get(RUN_ID_KEY) != run.id:
            return False
        await purge_session(app.state, record)
    await RunStore(getattr(app.state, "db_manager", None)).forget_session(run.org_id, run.id)
    return True
