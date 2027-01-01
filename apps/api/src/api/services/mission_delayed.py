"""Runs waiting to start (``mission_delayed_runs``): an event kept as it was received until it is
due, or until another run of its mission ends (``mission_admission``). Its own module, free of the run machinery, so the end of a run can postpone the next
attempt (``mission_delivery``) without importing what starts runs."""

from __future__ import annotations

import hashlib
import time
import uuid
from dataclasses import asdict, dataclass, fields, replace
from typing import Any, ClassVar

from sqlalchemy import delete, func, select
from sqlalchemy.dialects.postgresql import insert

from api.db.models import MissionDelayedRunModel, MissionRunModel
from api.services.mission_records import RunStore
from api.services.mission_schedule import MissionError
from specifications.interfaces.automation import (
    MAX_DELAYED_RUNS_PER_MISSION,
    OPEN_RUN_STATUSES,
    Mission,
    TriggerEvent,
)

TOO_MANY_WAITING = "This mission has too many runs waiting to start."


def retry_id_of(run_id: str) -> str:
    """The run that takes a postponed one's place: always the same, so a run settled twice (its
    replica stopped halfway) starts again once."""
    return f"run_{hashlib.sha256(f'{run_id}:again'.encode()).hexdigest()[:24]}"


def new_run_id() -> str:
    return f"run_{uuid.uuid4().hex[:12]}"


_TUPLES = frozenset({"labels", "topics", "caller_tools"})


def event_json(event: TriggerEvent) -> dict[str, Any]:
    return {key: list(value) if key in _TUPLES else value for key, value in asdict(event).items()}


def stamped(event: TriggerEvent) -> TriggerEvent:
    """``event`` with the moment the platform first took it."""
    return event if event.received_at else replace(event, received_at=time.time_ns())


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
    # Set once it waits for another run to end: the session it will work in, and its place.
    session_id: str = ""
    queued_at: int = 0


def scheduled_run(mission: Mission, now: int) -> DelayedRun:
    """The run of a schedule that has come: it waits, stored, for the moment it takes to start."""
    event = TriggerEvent(
        source="schedule",
        title=mission.name,
        body=f"Scheduled run of '{mission.name}'.",
        actor="schedule",
        trusted=True,
    )
    return DelayedRun(new_run_id(), mission.org_id, mission.id, event, "", now, now)


def row_of(run: DelayedRun) -> dict[str, Any]:
    return {**{f.name: getattr(run, f.name) for f in fields(run)}, "event": event_json(run.event)}


def _from_row(row: MissionDelayedRunModel) -> DelayedRun:
    return DelayedRun(
        id=row.id,
        org_id=row.org_id,
        mission_id=row.mission_id,
        event=event_from_json(dict(row.event or {})),
        fallback_owner=row.fallback_owner,
        due_at=row.due_at,
        created_at=row.created_at,
        session_id=row.session_id,
        queued_at=row.queued_at,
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
            waiting = [
                r for r in await self.of_mission(run.org_id, run.mission_id) if not r.queued_at
            ]
            if len(waiting) >= MAX_DELAYED_RUNS_PER_MISSION:
                raise MissionError(TOO_MANY_WAITING)
            self._MEMORY[run.id] = run
            return run
        row = MissionDelayedRunModel
        async with self._db.session(tenant_org_id=mission.org_id) as session:
            if await session.get(MissionRunModel, run.id) is not None:
                return run  # It started already: this is the same event, handed over twice.
            count = await session.scalar(
                select(func.count())
                .select_from(row)
                .where(row.mission_id == mission.id, row.queued_at == 0)
            )
            if (count or 0) >= MAX_DELAYED_RUNS_PER_MISSION:
                raise MissionError(TOO_MANY_WAITING)
            await session.execute(
                insert(row).values(**row_of(run)).on_conflict_do_nothing(index_elements=["id"])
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
            return sorted(waiting, key=lambda r: (r.due_at, r.queued_at))
        async with self._db.session(tenant_org_id=org_id) as session:
            rows = await session.execute(
                select(MissionDelayedRunModel)
                .where(
                    MissionDelayedRunModel.org_id == org_id,
                    MissionDelayedRunModel.mission_id == mission_id,
                )
                .order_by(MissionDelayedRunModel.due_at, MissionDelayedRunModel.queued_at)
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

    def may_hold(self, mission_id: str) -> bool:
        """Whether the mission may have runs waiting: only the database can tell for sure."""
        return self._db is not None or any(
            r.mission_id == mission_id for r in self._MEMORY.values()
        )

    async def startable(
        self, admin_db: Any, mission_id: str = "", org_id: str = ""
    ) -> dict[tuple[str, str], list[str]]:
        """The due runs that wait for no run of their own session, by (organization, mission), in
        the order they start. Every organization's (on the schema-owner connection), or one
        mission's. Nothing is claimed: a run leaves this list as it is recorded."""
        now = int(time.time())
        if self._db is None:
            due = [
                r
                for r in self._MEMORY.values()
                if r.due_at <= now and mission_id in ("", r.mission_id)
            ]
            rows = [(r.org_id, r.mission_id, r.id, r.session_id) for r in _in_order(due)]
            return _by_mission(rows, _busy_in_memory())
        row = MissionDelayedRunModel
        query = select(row.org_id, row.mission_id, row.id, row.session_id).where(row.due_at <= now)
        if mission_id:
            query = query.where(row.mission_id == mission_id)
        database = self._db if mission_id else admin_db
        async with database.session(tenant_org_id=org_id or None) as session:
            found = await session.execute(query.order_by(row.due_at, row.queued_at))
            rows = [(o, m, i, s) for o, m, i, s in found]
            missions = {mission for _, mission, _, _ in rows}
            open_runs = await session.scalars(
                select(MissionRunModel.session_id).where(
                    MissionRunModel.mission_id.in_(missions),
                    MissionRunModel.status.in_(OPEN_RUN_STATUSES),
                )
            )
            return _by_mission(rows, set(open_runs))


def _in_order(waiting: list[DelayedRun]) -> list[DelayedRun]:
    return sorted(waiting, key=lambda r: (r.due_at, r.queued_at))


def _busy_in_memory() -> set[str]:
    return {r.session_id for r, _ in RunStore._MEMORY.values() if r.status in OPEN_RUN_STATUSES}


def _by_mission(
    rows: list[tuple[str, str, str, str]], busy: set[str]
) -> dict[tuple[str, str], list[str]]:
    found: dict[tuple[str, str], list[str]] = {}
    for org_id, mission_id, run_id, session_id in rows:
        if not session_id or session_id not in busy:
            found.setdefault((org_id, mission_id), []).append(run_id)
    return found


# A run that could not start is tried again after a minute, then two, then four.
START_RETRY_SECONDS = 60


def start_retry_at(item: dict[str, Any]) -> int:
    event = item.get("event")
    attempt = int(event.get("attempt") or 0) if isinstance(event, dict) else 0
    return int(time.time()) + int(START_RETRY_SECONDS * 2**attempt)


# A run a harness limit kept from starting is tried again this many times, after the limit's
# reset when the provider said when, else after the pause (the member's concurrent harness turns).
MAX_LIMIT_RETRIES = 3
LIMIT_RETRY_PAUSE_SECONDS = 10 * 60


async def postpone_run(
    db_mgr: Any, mission: Mission, item: dict[str, Any], resets_at: int | None, run_id: str = ""
) -> int | None:
    """Keep a run's event to start it again (as ``run_id``) once what kept it allows; when it will
    start, or ``None`` when it will not (an old run without its event, retries spent, too many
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
