"""Runs waiting to start (``mission_delayed_runs``): an event kept as it was received until it
is due. Its own module, free of the run machinery, so the end of a run can postpone the next
attempt (``mission_delivery``) without importing what starts runs."""

from __future__ import annotations

import time
import uuid
from dataclasses import asdict, dataclass, fields, replace
from typing import Any, ClassVar

from sqlalchemy import delete, func, select

from api.db.models import MissionDelayedRunModel
from api.services.missions import MissionError
from specifications.interfaces.automation import (
    MAX_DELAYED_RUNS_PER_MISSION,
    Mission,
    TriggerEvent,
)


def new_run_id() -> str:
    return f"run_{uuid.uuid4().hex[:12]}"


_TUPLES = frozenset({"labels", "topics"})


def event_json(event: TriggerEvent) -> dict[str, Any]:
    return {key: list(value) if key in _TUPLES else value for key, value in asdict(event).items()}


def event_from_json(raw: dict[str, Any]) -> TriggerEvent:
    known = {f.name for f in fields(TriggerEvent)}
    values = {key: value for key, value in raw.items() if key in known}
    for key in _TUPLES & values.keys():
        values[key] = tuple(str(v) for v in values[key] or ())
    return TriggerEvent(**values)


@dataclass(frozen=True)
class DelayedRun:
    id: str
    org_id: str
    mission_id: str
    event: TriggerEvent
    fallback_owner: str
    due_at: int
    created_at: int


def _from_row(row: MissionDelayedRunModel) -> DelayedRun:
    return DelayedRun(
        id=row.id,
        org_id=row.org_id,
        mission_id=row.mission_id,
        event=event_from_json(dict(row.event or {})),
        fallback_owner=row.fallback_owner,
        due_at=row.due_at,
        created_at=row.created_at,
    )


class DelayedRunStore:
    """Delayed runs in PostgreSQL (tenant-scoped); a process-local dict without a database."""

    _MEMORY: ClassVar[dict[str, DelayedRun]] = {}

    def __init__(self, db_mgr: Any) -> None:
        self._db = (
            db_mgr if db_mgr is not None and getattr(db_mgr, "session_factory", None) else None
        )

    async def add(
        self,
        mission: Mission,
        event: TriggerEvent,
        fallback_owner: str,
        due_at: int,
        run_id: str = "",
    ) -> DelayedRun:
        """Keep the event until ``due_at``, under the id its run will have; refused once the
        mission has too many waiting."""
        run = DelayedRun(
            id=run_id or new_run_id(),
            org_id=mission.org_id,
            mission_id=mission.id,
            event=event,
            fallback_owner=fallback_owner,
            due_at=due_at,
            created_at=int(time.time()),
        )
        if self._db is None:
            if len(await self.of_mission(mission.org_id, mission.id)) >= (
                MAX_DELAYED_RUNS_PER_MISSION
            ):
                raise MissionError("This mission has too many runs waiting to start.")
            self._MEMORY[run.id] = run
            return run
        async with self._db.session(tenant_org_id=mission.org_id) as session:
            waiting = await session.scalar(
                select(func.count())
                .select_from(MissionDelayedRunModel)
                .where(MissionDelayedRunModel.mission_id == mission.id)
            )
            if (waiting or 0) >= MAX_DELAYED_RUNS_PER_MISSION:
                raise MissionError("This mission has too many runs waiting to start.")
            session.add(
                MissionDelayedRunModel(
                    id=run.id,
                    org_id=run.org_id,
                    mission_id=run.mission_id,
                    event=event_json(event),
                    fallback_owner=fallback_owner,
                    due_at=due_at,
                    created_at=run.created_at,
                )
            )
        return run

    async def of_mission(self, org_id: str, mission_id: str) -> list[DelayedRun]:
        """The mission's runs still waiting, the next one first."""
        if self._db is None:
            waiting = [
                r
                for r in self._MEMORY.values()
                if r.org_id == org_id and r.mission_id == mission_id
            ]
            return sorted(waiting, key=lambda r: r.due_at)
        async with self._db.session(tenant_org_id=org_id) as session:
            rows = await session.execute(
                select(MissionDelayedRunModel)
                .where(
                    MissionDelayedRunModel.org_id == org_id,
                    MissionDelayedRunModel.mission_id == mission_id,
                )
                .order_by(MissionDelayedRunModel.due_at)
            )
            return [_from_row(row) for row in rows.scalars()]

    async def get(self, org_id: str, run_id: str) -> DelayedRun | None:
        if self._db is None:
            held = self._MEMORY.get(run_id)
            return held if held is not None and held.org_id == org_id else None
        async with self._db.session(tenant_org_id=org_id) as session:
            row = await session.get(MissionDelayedRunModel, run_id)
            return _from_row(row) if row is not None and row.org_id == org_id else None

    async def withdraw(self, org_id: str, run_id: str) -> bool:
        """Take the run off the waiting ones; ``False`` when it started (or was withdrawn)."""
        if self._db is None:
            held = await self.get(org_id, run_id)
            return held is not None and self._MEMORY.pop(run_id, None) is not None
        async with self._db.session(tenant_org_id=org_id) as session:
            result = await session.execute(
                delete(MissionDelayedRunModel).where(
                    MissionDelayedRunModel.id == run_id, MissionDelayedRunModel.org_id == org_id
                )
            )
            return bool(getattr(result, "rowcount", 0))

    async def claim_due(self, admin_db: Any, now: float | None = None) -> list[DelayedRun]:
        """Due runs, each claimed by deleting its row. Runs on the schema-owner connection (it
        must see every tenant); a replica that loses the race gets ``rowcount == 0``."""
        moment = int(now if now is not None else time.time())
        if admin_db is None or self._db is None:
            due = [r for r in self._MEMORY.values() if r.due_at <= moment]
            for run in due:
                self._MEMORY.pop(run.id, None)
            return sorted(due, key=lambda r: r.due_at)
        claimed: list[DelayedRun] = []
        async with admin_db.session() as session:
            rows = await session.execute(
                select(MissionDelayedRunModel)
                .where(MissionDelayedRunModel.due_at <= moment)
                .order_by(MissionDelayedRunModel.due_at)
            )
            for row in rows.scalars().all():
                run = _from_row(row)
                result = await session.execute(
                    delete(MissionDelayedRunModel).where(MissionDelayedRunModel.id == run.id)
                )
                if getattr(result, "rowcount", 0):
                    claimed.append(run)
        return claimed


# A run a harness limit kept from starting is tried again this many times, after the limit's
# reset when the provider said when, else after the pause (the member's concurrent harness turns).
MAX_LIMIT_RETRIES = 3
LIMIT_RETRY_PAUSE_SECONDS = 10 * 60


async def postpone_run(
    db_mgr: Any, mission: Mission, item: dict[str, Any], resets_at: int | None, run_id: str = ""
) -> int | None:
    """Keep a run's event to start it again (as ``run_id``) once a harness limit allows; when it will start,
    or ``None`` when it will not (an old run without its event, retries spent, too many
    waiting)."""
    raw = item.get("event")
    if not isinstance(raw, dict) or not mission.enabled:
        return None
    event = event_from_json(raw)
    if event.attempt >= MAX_LIMIT_RETRIES:
        return None
    now = int(time.time())
    due_at = resets_at if resets_at and resets_at > now else now + LIMIT_RETRY_PAUSE_SECONDS
    try:
        await DelayedRunStore(db_mgr).add(
            mission,
            replace(event, attempt=event.attempt + 1),
            str(item.get("owner") or ""),
            due_at,
            run_id,
        )
    except MissionError:
        return None
    return due_at
