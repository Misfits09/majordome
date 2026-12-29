"""Which run may start now, and which waits for another to end.

One item (a pull request, an issue) has one session per mission, so one run at a time: a new event
waits for the current run, except on a mission that gates the merge, whose newer run replaces the
older. A mission runs at most ``governance.mission_concurrent_runs`` at once, and a schedule that
comes while its previous run still works is skipped. Whatever is decided is decided under the
mission's row lock and written in the same transaction, before anything that can fail: a run that
starts is recorded, one that waits is stored, one that is skipped says so in the list of runs.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, replace
from typing import Any, Literal

from sqlalchemy import delete, select, update

from api.db.models import MissionDelayedRunModel, MissionModel, MissionRunModel
from api.services.mission_delayed import DelayedRun, DelayedRunStore, row_of
from api.services.mission_records import START_FAILED, RunStore, run_row
from api.services.settings import effective_settings
from specifications.interfaces.automation import (
    LIVE_SOURCE,
    MAX_QUEUED_RUNS_PER_MISSION,
    OPEN_RUN_STATUSES,
    RERUN,
    Mission,
    MissionRun,
    TriggerEvent,
)

SKIPPED = "The previous scheduled run was still working."
WAITS_FOR_ITEM = "The run waits for the current run on the same item to end."
WAITS_FOR_MISSION = "The run waits: the mission has as many runs at once as it may have."
FULL = "This mission has too many runs waiting for another to end."
OFF = "The mission is switched off, or was deleted."

Status = Literal["started", "queued", "skipped", "duplicate", "full", "off"]


@dataclass(frozen=True)
class Admission:
    status: Status
    reason: str = ""
    # The open runs of the same item a gate's newer run takes over from.
    replaced: tuple[str, ...] = ()


@dataclass(frozen=True)
class _Known:
    """What the decision is made from, read under the mission's lock."""

    open_runs: tuple[tuple[str, str, str], ...]  # (id, session, source)
    waiting: tuple[tuple[str, str, str, int], ...]  # (id, session, source, queued_at)
    # The run itself: recorded already, or among the waiting ones.
    recorded: MissionRun | None
    is_waiting: bool


async def concurrent_runs_of(db_mgr: Any, org_id: str) -> int:
    """How many runs one mission of the organization may have at once; 0 for no limit."""
    settings = await effective_settings(db_mgr, org_id, "governance")
    return max(0, int(settings.get("mission_concurrent_runs") or 0))


def _decide(
    run: MissionRun,
    event: TriggerEvent,
    known: _Known,
    limit: int,
    replaces: bool,
    from_queue: bool,
) -> Admission:
    if known.recorded is not None and known.recorded.error_kind != START_FAILED:
        return Admission("duplicate")
    if known.is_waiting != from_queue:
        # Handed over twice, or started by another replica meanwhile.
        return Admission("duplicate")
    others = [w for w in known.waiting if w[0] != run.id]
    if run.source == LIVE_SOURCE:
        return Admission("started")  # Its caller is connected; live runs have a cap of their own.
    sources = [*(o[2] for o in known.open_runs), *(w[2] for w in others)]
    # A person who runs a scheduled run again wants it: only a firing gives way.
    if run.source == "schedule" and event.action != RERUN and "schedule" in sources:
        return Admission("skipped", SKIPPED)
    same_item = tuple(o[0] for o in known.open_runs if o[1] == run.session_id)
    if same_item and not replaces:
        return Admission("queued", WAITS_FOR_ITEM)
    mine = next((w[3] for w in known.waiting if w[0] == run.id), 0)
    ahead = [w for w in others if w[3] and (not mine or w[3] < mine)]
    if not replaces and any(w[1] == run.session_id for w in ahead):
        return Admission("queued", WAITS_FOR_ITEM)
    busy = {o[1] for o in known.open_runs}
    working = [o for o in known.open_runs if o[2] != LIVE_SOURCE and o[0] not in same_item]
    next_up = {w[1] for w in ahead if w[1] not in busy}
    if limit and len(working) + len(next_up) >= limit:
        return Admission("queued", WAITS_FOR_MISSION)
    return Admission("started", replaced=same_item)


class RunQueue:
    """Admits runs, in PostgreSQL or, without a database, in the process."""

    def __init__(self, db_mgr: Any) -> None:
        self._db_mgr = db_mgr
        self._db = (
            db_mgr if db_mgr is not None and getattr(db_mgr, "session_factory", None) else None
        )

    async def admit(
        self,
        mission: Mission,
        run: MissionRun,
        event: TriggerEvent,
        item: dict[str, Any],
        fallback_owner: str,
        *,
        replaces: bool,
        from_queue: bool,
    ) -> Admission:
        """Record ``run`` as started, waiting or skipped. ``from_queue``: it waits already."""
        limit = await concurrent_runs_of(self._db_mgr, mission.org_id)
        now = int(time.time())
        waits = DelayedRun(
            run.id, run.org_id, run.mission_id, event, fallback_owner, now, now,
            session_id=run.session_id, queued_at=time.time_ns(),
        )  # fmt: skip
        skipped = replace(run, status="skipped", session_id="", finished_at=now, error=SKIPPED)
        if self._db is None:
            known = self._in_memory(run)
            decided = _decide(run, event, known, limit, replaces, from_queue)
            admission = self._bounded(decided, known)
            self._keep_in_memory(admission, run, skipped, item, waits)
            return admission
        async with self._db.session(tenant_org_id=mission.org_id) as session:
            enabled = await session.scalar(
                select(MissionModel.enabled)
                .where(MissionModel.id == mission.id, MissionModel.org_id == mission.org_id)
                .with_for_update()
            )
            if enabled is None or not (enabled or run.source == "api"):
                return Admission("off", OFF)
            known = await _read(session, run)
            decided = _decide(run, event, known, limit, replaces, from_queue)
            admission = self._bounded(decided, known)
            await _write(session, admission, run, skipped, item, waits, from_queue)
        return admission

    @staticmethod
    def _bounded(admission: Admission, known: _Known) -> Admission:
        queued = sum(1 for w in known.waiting if w[3])
        full = admission.status == "queued" and not known.is_waiting
        return (
            Admission("full", FULL) if full and queued >= MAX_QUEUED_RUNS_PER_MISSION else admission
        )

    @staticmethod
    def _in_memory(run: MissionRun) -> _Known:
        recorded = RunStore._MEMORY.get(run.id)
        waiting = [r for r in DelayedRunStore._MEMORY.values() if r.mission_id == run.mission_id]
        return _Known(
            open_runs=tuple(
                (r.id, r.session_id, r.source)
                for r, _ in RunStore._MEMORY.values()
                if r.mission_id == run.mission_id and r.status in OPEN_RUN_STATUSES
            ),
            waiting=tuple(
                (r.id, r.session_id, r.event.source, r.queued_at)
                for r in waiting
                if r.queued_at or r.due_at <= time.time()
            ),
            recorded=recorded[0] if recorded else None,
            is_waiting=run.id in DelayedRunStore._MEMORY,
        )

    @staticmethod
    def _keep_in_memory(
        admission: Admission,
        run: MissionRun,
        skipped: MissionRun,
        item: dict[str, Any],
        waits: DelayedRun,
    ) -> None:
        held = DelayedRunStore._MEMORY
        if admission.status == "queued":
            before = held.get(run.id)
            if before is None or not before.queued_at:
                held[run.id] = waits
        elif admission.status in ("started", "skipped"):
            held.pop(run.id, None)
            kept = run if admission.status == "started" else skipped
            RunStore._MEMORY[run.id] = (kept, dict(item))


async def _read(session: Any, run: MissionRun) -> _Known:
    ran, waits = MissionRunModel, MissionDelayedRunModel
    open_runs = await session.execute(
        select(ran.id, ran.session_id, ran.source).where(
            ran.mission_id == run.mission_id, ran.status.in_(OPEN_RUN_STATUSES)
        )
    )
    source = waits.event["source"].as_string()
    waiting = await session.execute(
        select(waits.id, waits.session_id, source, waits.queued_at).where(
            waits.mission_id == run.mission_id,
            (waits.queued_at > 0) | (waits.due_at <= int(time.time())),
        )
    )
    row = await session.get(ran, run.id)
    recorded = None if row is None else replace(run, status=row.status, error_kind=row.error_kind)
    return _Known(
        open_runs=tuple((i, s, src) for i, s, src in open_runs),
        waiting=tuple((i, s, str(src or ""), at) for i, s, src, at in waiting),
        recorded=recorded,
        is_waiting=await session.scalar(select(waits.id).where(waits.id == run.id)) is not None,
    )


async def _write(
    session: Any,
    admission: Admission,
    run: MissionRun,
    skipped: MissionRun,
    item: dict[str, Any],
    waits: DelayedRun,
    from_queue: bool,
) -> None:
    row = MissionDelayedRunModel
    if admission.status == "queued":
        if from_queue:
            # Its delay is over: from here on it waits for a run, in the order it got here.
            await session.execute(
                update(row)
                .where(row.id == run.id, row.queued_at == 0)
                .values(session_id=waits.session_id, queued_at=waits.queued_at)
            )
        else:
            session.add(row(**row_of(waits)))
    elif admission.status in ("started", "skipped"):
        await session.execute(delete(row).where(row.id == run.id))
        # The same call after its first start failed.
        await session.execute(delete(MissionRunModel).where(MissionRunModel.id == run.id))
        session.add(run_row(run if admission.status == "started" else skipped, item))
