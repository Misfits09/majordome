"""A live run's connection and the calls its agent makes to its caller, as stored.

Every change of a run's state goes through ``LiveRunStore.change``: the row (and the run it is for)
is read, decided on and written under its lock, so of a connection lost here, a caller coming back
on another replica and a run that ends, each sees what the one before it did.
"""

from __future__ import annotations

import time
import uuid
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass, field, fields, replace
from typing import Any, ClassVar, Literal

from sqlalchemy import func, select, update

from api.db.models import LiveCallModel, LiveRunModel, MissionRunModel
from api.services.mission_records import RunStore
from specifications.interfaces.live import CallerTool, LiveOptions, LiveState


@dataclass(frozen=True)
class LiveRun:
    run_id: str
    org_id: str
    mission_id: str
    state: LiveState = "opening"
    session_id: str = ""
    # The member who opened it, if one did.
    caller_user_id: str = ""
    # The ``TriggerEvent`` the run starts with (``mission_delayed.event_json``).
    event: dict[str, Any] = field(default_factory=dict)
    tools: tuple[CallerTool, ...] = ()
    options: LiveOptions = field(default_factory=LiveOptions)
    # Hashes of the tokens that open it: the ticket, then the resume token the caller is known to
    # hold and the one it was sent since.
    ticket: str = ""
    resume_token: str = ""
    sent_token: str = ""
    # The connection that speaks for the caller; an older one is told it was replaced.
    connection_id: str = ""
    # When the caller was last heard, and when ``state`` last changed (epoch seconds).
    seen_at: int = 0
    changed_at: int = 0


_COLUMNS = ("run_id", "org_id", "mission_id", "state", "seen_at", "changed_at")
# Decides on a change: the run's connection and the status of its ``mission_runs`` row ("" before it
# exists, "ending" once its completion was claimed) -> what to write and the run's new status ("" to
# leave it), or ``None`` for no change.
Change = Callable[[LiveRun, str], tuple[LiveRun, str] | None]


def _details(run: LiveRun) -> dict[str, Any]:
    return {k: v for k, v in asdict(run).items() if k not in _COLUMNS}


def _run(row: LiveRunModel) -> LiveRun:
    known = {f.name for f in fields(LiveRun)} - set(_COLUMNS)
    details = {k: v for k, v in (row.details or {}).items() if k in known}
    return LiveRun(
        **{name: getattr(row, name) for name in _COLUMNS},
        **{
            **details,
            "tools": tuple(CallerTool(**t) for t in details.get("tools") or ()),
            "options": LiveOptions(**(details.get("options") or {})),
        },
    )


def _status(status: str, finished_at: int | None) -> str:
    return "ending" if status == "running" and finished_at else status


class LiveRunStore:
    """Live runs in PostgreSQL (tenant-scoped); a process-local dict without a database."""

    _MEMORY: ClassVar[dict[str, LiveRun]] = {}

    def __init__(self, db_mgr: Any) -> None:
        self._db = (
            db_mgr if db_mgr is not None and getattr(db_mgr, "session_factory", None) else None
        )

    async def create(self, run: LiveRun) -> LiveRun:
        now = int(time.time())
        run = replace(run, seen_at=now, changed_at=now)
        if self._db is None:
            self._MEMORY[run.run_id] = run
            return run
        async with self._db.session(tenant_org_id=run.org_id) as session:
            session.add(
                LiveRunModel(**{n: getattr(run, n) for n in _COLUMNS}, details=_details(run))
            )
        return run

    async def get(self, org_id: str, run_id: str) -> LiveRun | None:
        if self._db is None:
            held = self._MEMORY.get(run_id)
            return held if held is not None and held.org_id == org_id else None
        async with self._db.session(tenant_org_id=org_id) as session:
            row = await session.get(LiveRunModel, run_id)
            return _run(row) if row is not None and row.org_id == org_id else None

    async def open_count(self, org_id: str, mission_id: str) -> int:
        if self._db is None:
            return sum(
                r.mission_id == mission_id and r.state != "over" for r in self._MEMORY.values()
            )
        async with self._db.session(tenant_org_id=org_id) as session:
            count = await session.scalar(
                select(func.count())
                .select_from(LiveRunModel)
                .where(LiveRunModel.mission_id == mission_id, LiveRunModel.state != "over")
            )
            return int(count or 0)

    async def change(self, org_id: str, run_id: str, decide: Change) -> LiveRun | None:
        """Apply ``decide`` under the row's lock; the run as it is now, ``None`` when nothing
        changed (it is gone, or ``decide`` said so)."""
        now = int(time.time())
        if self._db is None:
            held = self._MEMORY.get(run_id)
            if held is None or held.org_id != org_id:
                return None
            ran = RunStore._MEMORY.get(run_id)
            decided = decide(held, _status(ran[0].status, ran[0].finished_at) if ran else "")
            if decided is None:
                return None
            run = _stamped(held, decided[0], now)
            self._MEMORY[run_id] = run
            if ran and decided[1]:
                RunStore._MEMORY[run_id] = (replace(ran[0], status=decided[1]), ran[1])
            return run
        async with self._db.session(tenant_org_id=org_id) as session:
            row = (
                await session.execute(
                    select(LiveRunModel)
                    .where(LiveRunModel.run_id == run_id, LiveRunModel.org_id == org_id)
                    .with_for_update()
                )
            ).scalar_one_or_none()
            if row is None:
                return None
            mission_run = (
                await session.execute(
                    select(MissionRunModel).where(MissionRunModel.id == run_id).with_for_update()
                )
            ).scalar_one_or_none()
            held = _run(row)
            decided = decide(
                held,
                _status(mission_run.status, mission_run.finished_at) if mission_run else "",
            )
            if decided is None:
                return None
            run = _stamped(held, decided[0], now)
            row.state, row.seen_at, row.changed_at = run.state, run.seen_at, run.changed_at
            row.details = _details(run)
            if mission_run is not None and decided[1]:
                mission_run.status = decided[1]
            return run

    async def seen(self, org_id: str, run_id: str) -> None:
        """The caller answered a ping: its connection is alive, wherever it is held."""
        now = int(time.time())
        if self._db is None:
            held = self._MEMORY.get(run_id)
            if held is not None:
                self._MEMORY[run_id] = replace(held, seen_at=now)
            return
        async with self._db.session(tenant_org_id=org_id) as session:
            await session.execute(
                update(LiveRunModel).where(LiveRunModel.run_id == run_id).values(seen_at=now)
            )

    async def delete(self, org_id: str, run_id: str) -> None:
        if self._db is None:
            self._MEMORY.pop(run_id, None)
            for call_id in [c.id for c in LiveCallStore._MEMORY.values() if c.run_id == run_id]:
                del LiveCallStore._MEMORY[call_id]
            return
        async with self._db.session(tenant_org_id=org_id) as session:
            row = await session.get(LiveRunModel, run_id)
            if row is not None:
                await session.delete(row)

    async def everywhere(self, admin_db: Any) -> list[LiveRun]:
        """Every live run of every organization, on the schema-owner connection (the sweep)."""
        if self._db is None or admin_db is None:
            return list(self._MEMORY.values())
        async with admin_db.session() as session:
            return [_run(row) for row in (await session.execute(select(LiveRunModel))).scalars()]


def _stamped(before: LiveRun, after: LiveRun, now: int) -> LiveRun:
    # A new ticket is valid as long as the first one was.
    changed = (after.state, after.ticket) != (before.state, before.ticket)
    return replace(after, changed_at=now) if changed else after


CallKind = Literal["tool", "credentials"]
CallState = Literal["open", "answered", "cancelled"]


@dataclass(frozen=True)
class LiveCall:
    """One thing the agent asked of the caller: a tool call, or new credentials for a server
    (``name``: the server's id)."""

    id: str
    run_id: str
    org_id: str
    kind: CallKind
    name: str
    arguments: dict[str, Any]
    state: CallState = "open"
    output: str = ""
    is_error: bool = False
    created_at: int = 0


_CALL_FIELDS = tuple(f.name for f in fields(LiveCall))


def new_call(org_id: str, run_id: str, kind: CallKind, name: str, args: dict[str, Any]) -> LiveCall:
    call_id = f"call_{uuid.uuid4().hex}"
    return LiveCall(call_id, run_id, org_id, kind, name, args, created_at=time.time_ns() // 1000)


class LiveCallStore:
    """The calls of live runs, in PostgreSQL (tenant-scoped) or a process-local dict."""

    _MEMORY: ClassVar[dict[str, LiveCall]] = {}

    def __init__(self, db_mgr: Any) -> None:
        self._db = (
            db_mgr if db_mgr is not None and getattr(db_mgr, "session_factory", None) else None
        )

    async def add(self, call: LiveCall) -> None:
        if self._db is None:
            self._MEMORY[call.id] = call
            return
        async with self._db.session(tenant_org_id=call.org_id) as session:
            session.add(LiveCallModel(**asdict(call)))

    async def get(self, org_id: str, call_id: str) -> LiveCall | None:
        if self._db is None:
            held = self._MEMORY.get(call_id)
            return held if held is not None and held.org_id == org_id else None
        async with self._db.session(tenant_org_id=org_id) as session:
            row = await session.get(LiveCallModel, call_id)
            return _call(row) if row is not None else None

    async def open_of(self, org_id: str, run_id: str) -> list[LiveCall]:
        """What the caller has not answered yet, oldest first."""
        if self._db is None:
            held = [c for c in self._MEMORY.values() if c.run_id == run_id and c.state == "open"]
            return sorted(held, key=lambda c: c.created_at)
        async with self._db.session(tenant_org_id=org_id) as session:
            rows = await session.execute(
                select(LiveCallModel)
                .where(LiveCallModel.run_id == run_id, LiveCallModel.state == "open")
                .order_by(LiveCallModel.created_at)
            )
            return [_call(row) for row in rows.scalars()]

    async def settle(
        self,
        org_id: str,
        run_id: str,
        call_ids: Sequence[str],
        state: CallState,
        *,
        kind: CallKind | None = None,
        output: str = "",
        is_error: bool = False,
    ) -> int:
        """Close the run's open calls among ``call_ids``; how many were open. The first answer to
        a call is the one that counts."""
        ends: dict[str, Any] = {"state": state, "output": output, "is_error": is_error}
        if self._db is None:
            found = [
                c
                for i in call_ids
                if (c := self._MEMORY.get(i)) is not None
                and c.run_id == run_id
                and c.state == "open"
                and kind in (None, c.kind)
            ]
            self._MEMORY.update({c.id: replace(c, **ends) for c in found})
            return len(found)
        clauses = [
            LiveCallModel.id.in_(call_ids),
            LiveCallModel.run_id == run_id,
            LiveCallModel.state == "open",
        ]
        if kind is not None:
            clauses.append(LiveCallModel.kind == kind)
        async with self._db.session(tenant_org_id=org_id) as session:
            done = await session.execute(update(LiveCallModel).where(*clauses).values(**ends))
            return int(getattr(done, "rowcount", 0) or 0)

    async def cancel_open(self, org_id: str, run_id: str) -> None:
        ids = [c.id for c in await self.open_of(org_id, run_id)]
        if ids:
            await self.settle(org_id, run_id, ids, "cancelled")


def _call(row: LiveCallModel) -> LiveCall:
    return LiveCall(**{name: getattr(row, name) for name in _CALL_FIELDS})
