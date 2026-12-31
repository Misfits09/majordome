"""What a mission run leaves behind: its record (``mission_runs``) and the session metadata the
run, its ``deliver`` tool and its deliveries share."""

from __future__ import annotations

import time
from collections.abc import Collection
from dataclasses import replace
from typing import Any, ClassVar, Literal

from sqlalchemy import delete, func, or_, select, tuple_, update
from sqlalchemy.ext.asyncio import AsyncSession

from api.db.models import MissionDeliveryModel, MissionRunModel
from specifications.interfaces.agent import ReviewBase
from specifications.interfaces.automation import OPEN_RUN_STATUSES, MissionRun

# The session metadata a mission run reads and writes.
MISSION_ID_KEY = "mission_id"
RUN_ID_KEY = "mission_run_id"
SCHEMA_KEY = "mission_output_schema"
OUTPUT_KEY = "mission_output"
REVIEWED_SHA_KEY = "review_last_sha"
# The base branch that review was against.
REVIEWED_BASE_KEY = "review_last_base"
# ``False`` on the session of a mission without GitHub writes: its turns read GitHub only.
GITHUB_WRITE_KEY = "mission_github_write"
# The session holds a run of one person's own mission (``mission_checks.checks_refusal_of``).
PERSONAL_RUN_KEY = "personal_mission"
# The pull requests the run opened: {"run_id": ..., "urls": [...]}, checked by its delivery.
PULL_REQUESTS_KEY = "mission_pull_requests"
# The toolset that carries the ``deliver`` tool into a run that has something to deliver.
MISSION_TOOLSET = "mission"
# The key of a run's item until its turn starts: who tries again if it cannot (``StartRetry``).
STARTING_KEY = "starting"
StartRetry = Literal["platform", "caller"]
# ``error_kind`` of a run that never got to its first step.
START_FAILED = "start_failed"
# How many runs a page of a mission's list shows.
RUNS_PER_PAGE = 50
# A failed run keeps the head of its turn's error: enough to act on, never a whole stack.
MAX_RUN_ERROR_CHARS = 2000


def forge_writes_of(metadata: Any) -> bool:
    """Whether a session's turns may change the forge: always, unless a mission said no."""
    return not (isinstance(metadata, dict) and metadata.get(GITHUB_WRITE_KEY) is False)


def review_base_of(metadata: Any) -> ReviewBase | None:
    """The branch the pull request a session reviews goes into; ``None`` when it reviews none."""
    if not isinstance(metadata, dict) or REVIEWED_BASE_KEY not in metadata:
        return None
    return ReviewBase(
        branch=str(metadata.get(REVIEWED_BASE_KEY) or ""),
        head=str(metadata.get(REVIEWED_SHA_KEY) or ""),
    )


def note_pull_request(url: str) -> Any:
    """A session mutation that records a pull request opened by the session's current run."""

    def apply(record: Any) -> None:
        known = dict(record.metadata) if isinstance(record.metadata, dict) else {}
        run_id = str(known.get(RUN_ID_KEY) or "")
        if not run_id:
            return
        kept = known.get(PULL_REQUESTS_KEY)
        urls = (
            list(kept.get("urls") or [])
            if isinstance(kept, dict) and kept.get("run_id") == run_id
            else []
        )
        if url not in urls:
            urls.append(url)
        known[PULL_REQUESTS_KEY] = {"run_id": run_id, "urls": urls}
        record.metadata = known

    return apply


def keep_output(metadata: dict[str, Any], run_id: str, output: Any) -> None:
    """Keep a run's result under its id until the run is settled (``drop_output``)."""
    metadata[OUTPUT_KEY] = {**_outputs(metadata), run_id: output}


def drop_output(metadata: dict[str, Any], run_id: str) -> None:
    if left := {k: v for k, v in _outputs(metadata).items() if k != run_id}:
        metadata[OUTPUT_KEY] = left
    else:
        metadata.pop(OUTPUT_KEY, None)


def output_of(metadata: dict[str, Any], run_id: str) -> Any:
    """What run ``run_id`` handed to ``deliver``, or ``None``."""
    return _outputs(metadata).get(run_id)


def _outputs(metadata: dict[str, Any]) -> dict[str, Any]:
    kept = metadata.get(OUTPUT_KEY)
    if not isinstance(kept, dict):
        return {}
    # As it was kept before, for one run: a run may have delivered just before an upgrade.
    if set(kept) == {"run_id", "output"}:
        return {str(kept["run_id"]): kept["output"]}
    return kept


def pull_requests_of(metadata: Any, run_id: str) -> list[str]:
    """The pull requests run ``run_id`` opened, as recorded on its session."""
    kept = metadata.get(PULL_REQUESTS_KEY) if isinstance(metadata, dict) else None
    if not isinstance(kept, dict) or kept.get("run_id") != run_id:
        return []
    return [str(url) for url in kept.get("urls") or []]


# -- runs ------------------------------------------------------------------------------------


def _run(row: MissionRunModel) -> MissionRun:
    return MissionRun(
        id=row.id,
        org_id=row.org_id,
        mission_id=row.mission_id,
        session_id=row.session_id,
        source=row.source,
        title=row.title,
        status=row.status,
        deliveries=tuple(row.deliveries or ()),
        started_at=row.started_at,
        finished_at=row.finished_at,
        error=row.error,
        error_kind=row.error_kind,
        caller_user_id=row.caller_user_id,
        result=row.result,
    )


async def delete_finished_runs(session: AsyncSession, org_id: str, before: int) -> dict[str, int]:
    """Delete the organization's runs that ended before ``before``, with their deliveries; how
    many of each. A run that works, or waits for its caller, is kept however old it is."""
    ended = func.coalesce(MissionRunModel.finished_at, MissionRunModel.started_at)
    expired = (
        MissionRunModel.org_id == org_id,
        MissionRunModel.status.not_in(OPEN_RUN_STATUSES),
        ended < before,
    )
    deliveries = await session.execute(
        delete(MissionDeliveryModel).where(
            MissionDeliveryModel.run_id.in_(select(MissionRunModel.id).where(*expired))
        )
    )
    runs = await session.execute(delete(MissionRunModel).where(*expired))
    return {
        "mission_deliveries": int(getattr(deliveries, "rowcount", 0) or 0),
        "mission_runs": int(getattr(runs, "rowcount", 0) or 0),
    }


def run_row(run: MissionRun, item: dict[str, Any]) -> MissionRunModel:
    return MissionRunModel(
        id=run.id,
        org_id=run.org_id,
        mission_id=run.mission_id,
        session_id=run.session_id,
        source=run.source,
        title=run.title[:255],
        item=dict(item),
        status=run.status,
        deliveries=[],
        started_at=run.started_at,
        finished_at=run.finished_at,
        error=run.error,
        caller_user_id=run.caller_user_id,
    )


# How long a replica may take to settle a run it claimed the end of.
STALE_END_SECONDS = 300


class RunStore:
    """Mission runs in PostgreSQL (tenant-scoped); a process-local dict without a database."""

    _MEMORY: ClassVar[dict[str, tuple[MissionRun, dict[str, Any]]]] = {}

    def __init__(self, db_mgr: Any) -> None:
        self._db = (
            db_mgr if db_mgr is not None and getattr(db_mgr, "session_factory", None) else None
        )

    async def create(self, run: MissionRun, item: dict[str, Any]) -> MissionRun:
        if self._db is None:
            self._MEMORY[run.id] = (run, dict(item))
            return run
        async with self._db.session(tenant_org_id=run.org_id) as session:
            session.add(run_row(run, item))
        return run

    async def get(self, org_id: str, run_id: str) -> tuple[MissionRun, dict[str, Any]] | None:
        if self._db is None:
            held = self._MEMORY.get(run_id)
            return held if held and held[0].org_id == org_id else None
        async with self._db.session(tenant_org_id=org_id) as session:
            row = await session.get(MissionRunModel, run_id)
            return (_run(row), dict(row.item or {})) if row and row.org_id == org_id else None

    async def note(self, org_id: str, run_id: str, key: str, value: Any) -> None:
        """Add ``key`` to the run's item (its check run, its pre-checks' results), under the
        row's lock: the run's start and its turn each note their own key."""
        if self._db is None:
            held = self._MEMORY.get(run_id)
            if held is not None and held[0].org_id == org_id:
                self._MEMORY[run_id] = (held[0], {**held[1], key: value})
            return
        async with self._db.session(tenant_org_id=org_id) as session:
            row = (
                await session.execute(
                    select(MissionRunModel)
                    .where(MissionRunModel.id == run_id, MissionRunModel.org_id == org_id)
                    .with_for_update()
                )
            ).scalar_one_or_none()
            if row is not None:
                row.item = {**(row.item or {}), key: value}

    async def begin(self, org_id: str, run_id: str) -> bool:
        """The run's turn starts now; ``False`` when the run was ended while it was starting."""
        now = int(time.time())
        if self._db is None:
            held = self._MEMORY.get(run_id)
            if held is None or held[0].status != "running" or held[0].finished_at:
                return False
            item = {k: v for k, v in held[1].items() if k != STARTING_KEY}
            self._MEMORY[run_id] = (replace(held[0], started_at=now), item)
            return True
        async with self._db.session(tenant_org_id=org_id) as session:
            row = await session.get(MissionRunModel, run_id, with_for_update=True)
            if row is None or row.status != "running" or row.finished_at:
                return False
            row.item = {k: v for k, v in (row.item or {}).items() if k != STARTING_KEY}
            row.started_at = now
            return True

    async def is_open(self, org_id: str, run_id: str) -> bool:
        found = await self.get(org_id, run_id)
        return (
            found is not None
            and found[0].status in OPEN_RUN_STATUSES
            and not (found[0].finished_at)
        )

    async def open_of(self, org_id: str, mission_id: str) -> list[str]:
        """The mission's runs that work, or wait for their caller."""
        if self._db is None:
            return [
                r.id
                for r, _ in self._MEMORY.values()
                if r.mission_id == mission_id and r.status in OPEN_RUN_STATUSES
            ]
        async with self._db.session(tenant_org_id=org_id) as session:
            rows = await session.scalars(
                select(MissionRunModel.id).where(
                    MissionRunModel.mission_id == mission_id,
                    MissionRunModel.status.in_(OPEN_RUN_STATUSES),
                )
            )
            return list(rows)

    async def forget_session(self, org_id: str, run_id: str) -> None:
        """The run's session is gone: the run names none."""
        if self._db is None:
            held = self._MEMORY.get(run_id)
            if held is not None:
                self._MEMORY[run_id] = (replace(held[0], session_id=""), held[1])
            return
        async with self._db.session(tenant_org_id=org_id) as session:
            await session.execute(
                update(MissionRunModel).where(MissionRunModel.id == run_id).values(session_id="")
            )

    async def of_mission(
        self,
        org_id: str,
        mission_id: str,
        limit: int = RUNS_PER_PAGE,
        *,
        before: str = "",
        statuses: Collection[str] = (),
    ) -> list[MissionRun]:
        """The mission's runs, newest first: those older than the run ``before``, in ``statuses``."""
        last = await self.get(org_id, before) if before else None
        if before and last is None:
            return []
        cursor = (last[0].started_at, last[0].id) if last is not None else None
        if self._db is None:
            runs = [
                r
                for r, _ in self._MEMORY.values()
                if r.mission_id == mission_id
                and (not statuses or r.status in statuses)
                and (cursor is None or (r.started_at, r.id) < cursor)
            ]
            return sorted(runs, key=lambda r: (r.started_at, r.id), reverse=True)[:limit]
        row = MissionRunModel
        query = select(row).where(row.org_id == org_id, row.mission_id == mission_id)
        if statuses:
            query = query.where(row.status.in_(statuses))
        if cursor is not None:
            query = query.where(tuple_(row.started_at, row.id) < cursor)
        async with self._db.session(tenant_org_id=org_id) as session:
            rows = await session.execute(
                query.order_by(row.started_at.desc(), row.id.desc()).limit(limit)
            )
            return [_run(found) for found in rows.scalars()]

    async def unfinished(self, admin_db: Any, older_than: int) -> list[tuple[str, str]]:
        """(organization, run) of every run still marked running, on the schema-owner connection."""
        cutoff = int(time.time()) - older_than
        if self._db is None or admin_db is None:
            return [
                (run.org_id, run.id)
                for run, _ in self._MEMORY.values()
                if run.status == "running" and run.started_at <= cutoff
            ]
        async with admin_db.session() as session:
            rows = await session.execute(
                select(MissionRunModel.org_id, MissionRunModel.id).where(
                    MissionRunModel.status == "running", MissionRunModel.started_at <= cutoff
                )
            )
            return [(str(org), str(run)) for org, run in rows.all()]

    async def claim_end(
        self, org_id: str, run_id: str, statuses: tuple[str, ...] = ("running",)
    ) -> bool:
        """Take the run's completion, so its result is delivered once. A claim whose process
        stopped before the run was settled lapses. A ``paused`` run completes only when someone
        ends it: its stopped turn says nothing about it."""
        now = int(time.time())
        if self._db is None:
            held = self._MEMORY.get(run_id)
            if held is None or held[0].status not in statuses or held[0].finished_at:
                return False
            self._MEMORY[run_id] = (replace(held[0], finished_at=now), held[1])
            return True
        async with self._db.session(tenant_org_id=org_id) as session:
            claimed = await session.execute(
                update(MissionRunModel)
                .where(
                    MissionRunModel.id == run_id,
                    MissionRunModel.status.in_(statuses),
                    or_(
                        MissionRunModel.finished_at.is_(None),
                        MissionRunModel.finished_at < now - STALE_END_SECONDS,
                    ),
                )
                .values(finished_at=now)
            )
            return bool(getattr(claimed, "rowcount", 0))

    async def finish(
        self,
        org_id: str,
        run_id: str,
        status: str,
        deliveries: list[dict[str, str]],
        *,
        error: str | None = None,
        error_kind: str | None = None,
        result: dict[str, Any] | None = None,
    ) -> None:
        fields: dict[str, Any] = {
            "status": status,
            "deliveries": deliveries,
            "finished_at": int(time.time()),
            "error": error[:MAX_RUN_ERROR_CHARS] if error else None,
            "error_kind": error_kind,
            "result": result,
        }
        if self._db is None:
            held = self._MEMORY.get(run_id)
            if held is not None:
                run = replace(held[0], **{**fields, "deliveries": tuple(deliveries)})
                self._MEMORY[run_id] = (run, held[1])
            return
        async with self._db.session(tenant_org_id=org_id) as session:
            await session.execute(
                update(MissionRunModel).where(MissionRunModel.id == run_id).values(**fields)
            )
