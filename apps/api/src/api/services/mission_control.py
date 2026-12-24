"""What a person does to a mission's run once it exists: cancel it, or run its event again."""

from __future__ import annotations

from dataclasses import replace
from typing import Any

from fastapi import FastAPI

from api.services.mission_delayed import DelayedRunStore, event_from_json, new_run_id
from api.services.mission_delays import start_or_delay
from api.services.mission_delivery import end_run, mission_store
from api.services.mission_records import RunStore
from api.services.mission_runs import RunOutcome, start_run
from api.services.run_credentials import RunCredentialStore, Sealed
from api.services.waits import get_wait_store
from api.turns.stop import withdraw_what_follows
from specifications.interfaces.automation import RERUN, Mission, TriggerEvent


async def cancel_run(app: FastAPI, mission: Mission, run_id: str, reason: str) -> bool:
    """Cancel a run that waits or runs; ``False`` when it is over already."""
    db_mgr = getattr(app.state, "db_manager", None)
    if await DelayedRunStore(db_mgr).withdraw(mission.org_id, run_id):
        await RunCredentialStore(db_mgr).delete(mission.org_id, run_id)
        return True
    # The run's end is taken before its turn is stopped: the turn's own end would otherwise
    # settle it as a run that failed.
    run = await end_run(app, mission, run_id, "cancelled", reason)
    if run is None:
        return False
    await stop_session(app, mission.org_id, run.session_id)
    await mission_store(app).mark_run(mission.org_id, mission.id, run.session_id, "cancelled")
    return True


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


async def run_again(
    app: FastAPI, mission: Mission, run_id: str, caller_user_id: str, sealed: Sealed
) -> RunOutcome | None:
    """A new run of the event ``run_id`` was about, with its own credentials; ``None`` for a run kept without its event."""
    found = await RunStore(getattr(app.state, "db_manager", None)).get(mission.org_id, run_id)
    if found is None:
        return None
    item: dict[str, Any] = found[1]
    raw = item.get("event")
    if not isinstance(raw, dict):
        return None
    event = replace(event_from_json(raw), attempt=0, action=RERUN, caller_user_id=caller_user_id)
    owner = str(item.get("owner") or "")
    return await start_with(app, mission, event, sealed, new_run_id(), fallback_owner=owner)


async def start_with(
    app: FastAPI,
    mission: Mission,
    event: TriggerEvent,
    sealed: Sealed,
    run_id: str,
    *,
    fallback_owner: str = "",
    delayed: bool = False,
) -> RunOutcome:
    """Start the run (after its trigger's delay, when ``delayed``) with its caller's credentials
    stored first; they go if it does not start."""
    start = start_or_delay if delayed else start_run
    store = RunCredentialStore(getattr(app.state, "db_manager", None))
    if sealed:
        await store.put(mission.org_id, mission.id, run_id, sealed)
    kept = False
    try:
        outcome = await start(app, mission, event, fallback_owner=fallback_owner, run_id=run_id)
        kept = outcome.status != "ignored"
        return outcome
    finally:
        if sealed and not kept:
            await store.delete(mission.org_id, run_id)
