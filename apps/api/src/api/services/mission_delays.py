"""Mission runs that start later: after a trigger's ``delay_minutes``, when a schedule has come, or
once the run they wait for ends.

``start_or_delay`` is what every event source calls instead of ``start_run``: without a delay the
run starts at once; with one, the event is stored (``mission_delayed_runs``) and the mission
scheduler starts the run once it is due. The event is kept as it was received, so the run reads
exactly what it would have read at once, and the mission is read again when the run starts: one
switched off or deleted meanwhile starts nothing. A row goes only as its run is recorded
(``mission_admission``), so any replica may start it, and none loses it.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from typing import Any

from fastapi import FastAPI

from api.db.session import current_tenant_org_id
from api.services.fair_share import fair_share_of
from api.services.mission_admission import WAITS_FOR_MISSION
from api.services.mission_delayed import DelayedRunStore, new_run_id, stamped
from api.services.mission_delivery import mission_store
from api.services.mission_records import StartRetry
from api.services.mission_runs import RunOutcome, start_run
from api.services.mission_schedule import MissionError
from api.services.run_credentials import RunCredentialStore
from api.services.shutdown import is_draining
from specifications.interfaces.automation import (
    Mission,
    TriggerEvent,
    trigger_delay,
)

logger = logging.getLogger(__name__)
_background: set[asyncio.Task[None]] = set()


def delayed_run_store(app: FastAPI) -> DelayedRunStore:
    return DelayedRunStore(getattr(app.state, "db_manager", None))


async def start_or_delay(
    app: FastAPI,
    mission: Mission,
    event: TriggerEvent,
    fallback_owner: str = "",
    run_id: str = "",
    retry: StartRetry = "caller",
) -> RunOutcome:
    """Start the run now, or keep the event until the delay of the trigger that took it. The run
    has its id from here on, whenever it starts."""
    run_id = run_id or new_run_id()
    event = stamped(event)
    delay = trigger_delay(mission.triggers, event)
    if not delay:
        return await start_run(
            app, mission, event, fallback_owner=fallback_owner, run_id=run_id, retry=retry
        )
    due_at = int(time.time()) + delay
    token = current_tenant_org_id.set(mission.org_id)
    try:
        await delayed_run_store(app).add(mission, event, fallback_owner, due_at, run_id)
    except MissionError as err:
        return RunOutcome("ignored", mission_id=mission.id, reason=str(err), refused=True)
    finally:
        current_tenant_org_id.reset(token)
    minutes = delay // 60
    return RunOutcome(
        "scheduled",
        mission_id=mission.id,
        run_id=run_id,
        reason=f"The run starts in {minutes} minute{'s' if minutes != 1 else ''}.",
        starts_at=due_at,
    )


# Missions whose waiting runs are started at once, in all and for one organization: a start may
# wait for a git host.
STARTS_AT_ONCE = 16
STARTS_AT_ONCE_PER_ORG = 4


async def start_due_runs(app: FastAPI, admin_db: Any, patience: float | None = None) -> None:
    """Start every waiting run that is due and may start. ``patience``: how long the slow ones are
    waited for (they go on)."""
    waiting = await delayed_run_store(app).startable(admin_db)
    await _start_waiting(app, waiting, patience)


def start_next_runs(app: FastAPI, org_id: str, mission_id: str) -> None:
    """A run of the mission ended: start what waited for it, now rather than at the next round."""
    store = delayed_run_store(app)
    if not store.may_hold(mission_id) or is_draining():
        return

    async def start() -> None:
        try:
            waiting = await store.startable(None, mission_id, org_id)
            await _start_waiting(app, waiting, None)
        except Exception:
            logger.exception("The next run of mission %s could not start yet", mission_id)

    task = asyncio.create_task(start())
    _background.add(task)
    task.add_done_callback(_background.discard)


async def _start_waiting(
    app: FastAPI, waiting: dict[tuple[str, str], list[str]], patience: float | None
) -> None:
    def job(org_id: str, run_ids: list[str]) -> Callable[[], Awaitable[object]]:
        return lambda: _start_in_order(app, org_id, run_ids)

    share = fair_share_of(app, "mission_starts", STARTS_AT_ONCE, STARTS_AT_ONCE_PER_ORG)
    # Under the first run's id: a round that finds more to start is not held up by this one.
    jobs = [(org_id, run_ids[0], job(org_id, run_ids)) for (org_id, _), run_ids in waiting.items()]
    await share.run(jobs, patience)


async def _start_in_order(app: FastAPI, org_id: str, run_ids: list[str]) -> None:
    """Start one mission's waiting runs, until it has as many as it may."""
    for run_id in run_ids:
        if is_draining():
            return
        try:
            outcome = await _start_one(app, org_id, run_id)
        except Exception:
            # Nothing was recorded, or its start is taken up by the sweep: the others go on.
            logger.exception("The waiting run %s could not start", run_id)
            continue
        if outcome is not None and outcome.reason == WAITS_FOR_MISSION:
            return


async def _start_one(app: FastAPI, org_id: str, run_id: str) -> RunOutcome | None:
    store = delayed_run_store(app)
    run = await store.get(org_id, run_id)
    if run is None:
        return None
    mission = await mission_store(app).get(org_id, run.mission_id)
    if mission is None or not (mission.enabled or run.event.source == "api"):
        logger.info("Waiting run %s dropped: its mission is gone or off", run.id)
        await store.withdraw(org_id, run.id)
        await RunCredentialStore(getattr(app.state, "db_manager", None)).delete(org_id, run.id)
        return None
    return await start_run(
        app, mission, run.event, fallback_owner=run.fallback_owner, waiting=run, retry="platform"
    )
