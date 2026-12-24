"""Delayed mission runs: an event a trigger takes with ``delay_minutes`` starts its run later.

``start_or_delay`` is what every event source calls instead of ``start_run``: without a delay the
run starts at once; with one, the event is stored (``mission_delayed_runs``) and the mission
scheduler starts the run once it is due (``claim_due``). The event is kept as it was received,
so the run reads exactly what it would have read at once, and the mission is read again when the
run starts: one switched off or deleted meanwhile starts nothing.
"""

from __future__ import annotations

import logging
import time
from typing import Any

from fastapi import FastAPI

from api.db.session import current_tenant_org_id
from api.services.mission_delayed import DelayedRunStore, new_run_id
from api.services.mission_delivery import mission_store
from api.services.mission_runs import RunOutcome, start_run
from api.services.missions import MissionError
from api.services.run_credentials import RunCredentialStore
from specifications.interfaces.automation import (
    Mission,
    TriggerEvent,
    trigger_delay,
)

logger = logging.getLogger(__name__)


def delayed_run_store(app: FastAPI) -> DelayedRunStore:
    return DelayedRunStore(getattr(app.state, "db_manager", None))


async def start_or_delay(
    app: FastAPI,
    mission: Mission,
    event: TriggerEvent,
    fallback_owner: str = "",
    run_id: str = "",
) -> RunOutcome:
    """Start the run now, or keep the event until the delay of the trigger that took it. The run
    has its id from here on, whenever it starts."""
    run_id = run_id or new_run_id()
    delay = trigger_delay(mission.triggers, event)
    if not delay:
        return await start_run(app, mission, event, fallback_owner=fallback_owner, run_id=run_id)
    due_at = int(time.time()) + delay
    token = current_tenant_org_id.set(mission.org_id)
    try:
        await delayed_run_store(app).add(mission, event, fallback_owner, due_at, run_id)
    except MissionError as err:
        return RunOutcome("ignored", mission_id=mission.id, reason=str(err))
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


async def start_due_runs(app: FastAPI, admin_db: Any) -> None:
    """Start every delayed run that is due, if its mission still exists and is switched on."""
    store = mission_store(app)
    for run in await delayed_run_store(app).claim_due(admin_db):
        mission = await store.get(run.org_id, run.mission_id)
        if mission is None or not mission.enabled:
            logger.info("Delayed run %s dropped: its mission is gone or off", run.id)
            await RunCredentialStore(getattr(app.state, "db_manager", None)).delete(
                run.org_id, run.id
            )
            continue
        try:
            await start_run(
                app, mission, run.event, fallback_owner=run.fallback_owner, run_id=run.id
            )
        except Exception as err:
            logger.exception("Delayed run of mission %s could not start: %s", mission.id, err)
            await store.mark_run(mission.org_id, mission.id, None, "failed")
