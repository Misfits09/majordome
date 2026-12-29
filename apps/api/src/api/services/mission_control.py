"""What a person does to a mission's run once it exists: cancel it, or run its event again."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from functools import partial
from typing import Any

from fastapi import FastAPI

from api.services.mission_delayed import DelayedRunStore, event_from_json, new_run_id
from api.services.mission_delays import start_or_delay
from api.services.mission_delivery import end_run, mission_store
from api.services.mission_records import RunStore
from api.services.mission_runs import RunOutcome, start_run
from api.services.mission_sessions import stop_run
from api.services.run_credentials import RunCredentialStore, Sealed
from specifications.interfaces.automation import RERUN, Mission, TriggerEvent


async def cancel_run(app: FastAPI, mission: Mission, run_id: str, reason: str) -> bool:
    """Cancel a run that waits or runs; ``False`` when it is over already."""
    db_mgr = getattr(app.state, "db_manager", None)
    if await DelayedRunStore(db_mgr).withdraw(mission.org_id, run_id):
        await RunCredentialStore(db_mgr).delete(mission.org_id, run_id)
        return True
    run = await end_run(app, mission, run_id, "cancelled", reason, partial(stop_run, app))
    if run is None:
        return False
    await mission_store(app).mark_run(mission.org_id, mission.id, run.session_id, "cancelled")
    return True


DELETED = "The mission was deleted."
# Runs that were starting while the mission's others were ended are ended in another round.
ENDING_ROUNDS = 5
ENDING_PAUSE_SECONDS = 0.5


async def end_mission(app: FastAPI, mission: Mission) -> bool:
    """Delete a mission once nothing works for it; ``False`` when a run would not end. It is
    switched off first, so no event starts another run meanwhile."""
    store = mission_store(app)
    db_mgr = getattr(app.state, "db_manager", None)
    waiting, runs = DelayedRunStore(db_mgr), RunStore(db_mgr)
    await store.switch(mission.org_id, mission.id, False)
    for _ in range(ENDING_ROUNDS):
        ids = [run.id for run in await waiting.of_mission(mission.org_id, mission.id)]
        for run_id in [*ids, *await runs.open_of(mission.org_id, mission.id)]:
            await cancel_run(app, mission, run_id, DELETED)
        if await store.delete(mission.org_id, mission.id):
            return True
        if await store.get(mission.org_id, mission.id) is None:
            return True
        await asyncio.sleep(ENDING_PAUSE_SECONDS)
    return False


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
    owner = str(item.get("owner") or caller_user_id)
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
