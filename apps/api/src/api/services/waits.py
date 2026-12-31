"""Durable persistence and atomic claims for session waits.

Persists wait conditions (timers, process exits, GitHub CI/reviews) with forced
Row-Level Security so wait state and scheduled resumptions survive process restarts
and leader failovers.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Sequence
from copy import deepcopy
from dataclasses import dataclass, field, replace
from typing import Any, Protocol

from sqlalchemy import and_, or_, select, update

from api.db.models import SessionWaitModel
from api.db.session import DatabaseSessionManager

logger = logging.getLogger(__name__)

# The process that registered a wait ends it at its deadline; the sweeper steps in only when
# that process is gone, so it leaves it this long.
SWEEP_GRACE_SECONDS = 10
# A wait claimed by a process that stopped before it woke the session is claimed again.
STALE_CLAIM_SECONDS = 120
# The process watching a wait renews its watch well within the lease; once it has passed, that
# process is gone and another one takes the watch over.
WATCH_BEAT_SECONDS = 10.0
WATCH_LEASE_SECONDS = 30


@dataclass
class SessionWait:
    id: str
    session_id: str
    tenant_org_id: str
    kind: str  # "time", "process_exit", "github_ci", "github_pr"
    target: str
    deadline: int
    status: str = "waiting"  # "waiting", "claimed", "completed", "failed", "cancelled"
    wake_prompt: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)
    created_at: int = field(default_factory=lambda: int(time.time()))
    claimed_at: int | None = None
    completed_at: int | None = None
    watched_until: int | None = None


class WaitStoreProtocol(Protocol):
    async def create_wait(self, wait: SessionWait) -> SessionWait: ...
    async def get_wait(
        self, session_id: str, wait_id: str, tenant_org_id: str
    ) -> SessionWait | None: ...
    async def list_active_waits(self, session_id: str, tenant_org_id: str) -> list[SessionWait]: ...
    async def claim_wait(self, session_id: str, wait_id: str, tenant_org_id: str) -> bool:
        """Take an open wait to wake its session; False when it is over or another has it."""
        ...

    async def watch_wait(
        self, session_id: str, wait_id: str, tenant_org_id: str, until: int
    ) -> bool:
        """Say the wait is being watched until ``until``; False when it is no longer open."""
        ...

    async def resolve_wait(
        self, session_id: str, wait_id: str, tenant_org_id: str, status: str = "completed"
    ) -> SessionWait | None: ...


class InMemoryWaitStore(WaitStoreProtocol):
    """In-memory store for unit tests and local mock runs."""

    def __init__(self) -> None:
        self._waits: dict[tuple[str, str, str], SessionWait] = {}

    async def create_wait(self, wait: SessionWait) -> SessionWait:
        key = (wait.tenant_org_id, wait.session_id, wait.id)
        self._waits[key] = deepcopy(wait)
        return wait

    async def get_wait(
        self, session_id: str, wait_id: str, tenant_org_id: str
    ) -> SessionWait | None:
        return deepcopy(self._waits.get((tenant_org_id, session_id, wait_id)))

    async def list_active_waits(self, session_id: str, tenant_org_id: str) -> list[SessionWait]:
        return [
            deepcopy(w)
            for (org, sess, _), w in self._waits.items()
            if org == tenant_org_id and sess == session_id and w.status in ("waiting", "claimed")
        ]

    async def claim_wait(self, session_id: str, wait_id: str, tenant_org_id: str) -> bool:
        wait = self._waits.get((tenant_org_id, session_id, wait_id))
        if wait is None or wait.status != "waiting":
            return False
        wait.status, wait.claimed_at = "claimed", int(time.time())
        return True

    async def watch_wait(
        self, session_id: str, wait_id: str, tenant_org_id: str, until: int
    ) -> bool:
        wait = self._waits.get((tenant_org_id, session_id, wait_id))
        if wait is None or wait.status != "waiting":
            return False
        wait.watched_until = until
        return True

    async def resolve_wait(
        self, session_id: str, wait_id: str, tenant_org_id: str, status: str = "completed"
    ) -> SessionWait | None:
        key = (tenant_org_id, session_id, wait_id)
        wait = self._waits.get(key)
        if wait is None:
            return None
        wait.status = status
        wait.completed_at = int(time.time())
        return deepcopy(wait)


class PostgresWaitStore(WaitStoreProtocol):
    """PostgreSQL storage with forced Row-Level Security for durable waits."""

    def __init__(self, db_mgr: DatabaseSessionManager) -> None:
        self.db_mgr = db_mgr

    async def create_wait(self, wait: SessionWait) -> SessionWait:
        async with self.db_mgr.session(tenant_org_id=wait.tenant_org_id) as session:
            model = SessionWaitModel(
                id=wait.id,
                session_id=wait.session_id,
                org_id=wait.tenant_org_id,
                kind=wait.kind,
                target=wait.target,
                deadline=wait.deadline,
                status=wait.status,
                wake_prompt=wait.wake_prompt,
                metadata_json=wait.metadata,
                created_at=wait.created_at,
                claimed_at=wait.claimed_at,
                completed_at=wait.completed_at,
                watched_until=wait.watched_until,
            )
            session.add(model)
            await session.commit()
            return wait

    async def get_wait(
        self, session_id: str, wait_id: str, tenant_org_id: str
    ) -> SessionWait | None:
        async with self.db_mgr.session(tenant_org_id=tenant_org_id) as session:
            stmt = select(SessionWaitModel).where(
                SessionWaitModel.session_id == session_id,
                SessionWaitModel.id == wait_id,
            )
            res = await session.execute(stmt)
            row = res.scalar_one_or_none()
            return _to_wait(row) if row else None

    async def list_active_waits(self, session_id: str, tenant_org_id: str) -> list[SessionWait]:
        async with self.db_mgr.session(tenant_org_id=tenant_org_id) as session:
            stmt = (
                select(SessionWaitModel)
                .where(
                    SessionWaitModel.session_id == session_id,
                    SessionWaitModel.status.in_(("waiting", "claimed")),
                )
                .order_by(SessionWaitModel.created_at.asc())
            )
            res = await session.execute(stmt)
            return [_to_wait(row) for row in res.scalars()]

    async def claim_wait(self, session_id: str, wait_id: str, tenant_org_id: str) -> bool:
        async with self.db_mgr.session(tenant_org_id=tenant_org_id) as session:
            claimed = await session.execute(
                update(SessionWaitModel)
                .where(
                    SessionWaitModel.session_id == session_id,
                    SessionWaitModel.id == wait_id,
                    SessionWaitModel.status == "waiting",
                )
                .values(status="claimed", claimed_at=int(time.time()))
            )
            return bool(getattr(claimed, "rowcount", 0))

    async def watch_wait(
        self, session_id: str, wait_id: str, tenant_org_id: str, until: int
    ) -> bool:
        async with self.db_mgr.session(tenant_org_id=tenant_org_id) as session:
            watched = await session.execute(
                update(SessionWaitModel)
                .where(
                    SessionWaitModel.session_id == session_id,
                    SessionWaitModel.id == wait_id,
                    SessionWaitModel.status == "waiting",
                )
                .values(watched_until=until)
            )
            return bool(getattr(watched, "rowcount", 0))

    async def resolve_wait(
        self, session_id: str, wait_id: str, tenant_org_id: str, status: str = "completed"
    ) -> SessionWait | None:
        async with self.db_mgr.session(tenant_org_id=tenant_org_id) as session:
            stmt = select(SessionWaitModel).where(
                SessionWaitModel.session_id == session_id,
                SessionWaitModel.id == wait_id,
            )
            res = await session.execute(stmt)
            row = res.scalar_one_or_none()
            if row is None:
                return None
            row.status = status
            row.completed_at = int(time.time())
            await session.commit()
            return _to_wait(row)


def _to_wait(row: SessionWaitModel) -> SessionWait:
    return SessionWait(
        id=row.id,
        session_id=row.session_id,
        tenant_org_id=row.org_id,
        kind=row.kind,
        target=row.target,
        deadline=row.deadline,
        status=row.status,
        wake_prompt=row.wake_prompt,
        metadata=dict(row.metadata_json) if row.metadata_json else {},
        created_at=row.created_at,
        claimed_at=row.claimed_at,
        completed_at=row.completed_at,
        watched_until=row.watched_until,
    )


async def settle_waits(
    store: WaitStoreProtocol,
    session_id: str,
    tenant_org_id: str,
    *,
    status: str,
    kind: str | None = None,
    target: str | None = None,
) -> int:
    """Close the session's open waits (those on ``kind``/``target`` when given).

    A wait left open after its result arrived, or after the person stopped the session, wakes
    the session again at its deadline with nothing to do but start work nobody asked for.
    """
    settled = 0
    for wait in await store.list_active_waits(session_id, tenant_org_id):
        if (kind is None or wait.kind == kind) and (target is None or wait.target == target):
            await store.resolve_wait(session_id, wait.id, tenant_org_id, status=status)
            settled += 1
    return settled


_in_memory_wait_store = InMemoryWaitStore()


def get_wait_store(db_mgr: DatabaseSessionManager | None) -> WaitStoreProtocol:
    if db_mgr is None or not getattr(db_mgr, "session_factory", None):
        return _in_memory_wait_store
    return PostgresWaitStore(db_mgr)


async def claim_due_waits(
    admin_db: DatabaseSessionManager | None,
    store: WaitStoreProtocol,
    now: float | None = None,
) -> list[SessionWait]:
    """Claim, across all tenants, the waits nobody ended: past their deadline, or claimed by a
    process that stopped before waking the session. Runs on the schema-owner connection; a lost
    race gets ``rowcount == 0``."""
    moment = int(now if now is not None else time.time())
    stale = moment - STALE_CLAIM_SECONDS
    if admin_db is None or isinstance(store, InMemoryWaitStore):
        held = getattr(store, "_waits", {})
        due = [
            w
            for w in held.values()
            if (w.status == "waiting" and w.deadline <= moment)
            or (w.status == "claimed" and (w.claimed_at or 0) < stale)
        ]
        for wait in due:
            wait.status, wait.claimed_at = "claimed", moment
        return due

    claimable = or_(
        and_(SessionWaitModel.status == "waiting", SessionWaitModel.deadline <= moment),
        and_(SessionWaitModel.status == "claimed", SessionWaitModel.claimed_at < stale),
    )
    claimed: list[SessionWait] = []
    async with admin_db.session() as session:
        rows = (await session.execute(select(SessionWaitModel).where(claimable))).scalars().all()
        for row in rows:
            wait = replace(_to_wait(row), status="claimed", claimed_at=moment)
            result = await session.execute(
                update(SessionWaitModel)
                .where(SessionWaitModel.id == row.id, claimable)
                .values(status="claimed", claimed_at=moment)
                .execution_options(synchronize_session=False)
            )
            if getattr(result, "rowcount", 0):
                claimed.append(wait)
    return claimed


async def claim_unwatched_waits(
    admin_db: DatabaseSessionManager | None,
    store: WaitStoreProtocol,
    kinds: Sequence[str],
    now: float | None = None,
) -> list[SessionWait]:
    """Take over, across all tenants, the watch of the open waits of ``kinds`` whose watcher
    stopped. Each is given to one caller."""
    moment = int(now if now is not None else time.time())
    lease = moment + WATCH_LEASE_SECONDS
    if admin_db is None or isinstance(store, InMemoryWaitStore):
        unwatched = [
            w
            for w in getattr(store, "_waits", {}).values()
            if w.status == "waiting"
            and w.kind in kinds
            and w.deadline > moment
            and (w.watched_until or 0) < moment
        ]
        for wait in unwatched:
            wait.watched_until = lease
        return unwatched

    claimable = and_(
        SessionWaitModel.status == "waiting",
        SessionWaitModel.kind.in_(list(kinds)),
        SessionWaitModel.deadline > moment,
        or_(SessionWaitModel.watched_until.is_(None), SessionWaitModel.watched_until < moment),
    )
    claimed: list[SessionWait] = []
    async with admin_db.session() as session:
        rows = (await session.execute(select(SessionWaitModel).where(claimable))).scalars().all()
        for row in rows:
            wait = replace(_to_wait(row), watched_until=lease)
            result = await session.execute(
                update(SessionWaitModel)
                .where(SessionWaitModel.id == row.id, claimable)
                .values(watched_until=lease)
                .execution_options(synchronize_session=False)
            )
            if getattr(result, "rowcount", 0):
                claimed.append(wait)
    return claimed


def group_waits_by_session(waits: Sequence[SessionWait]) -> dict[str, list[SessionWait]]:
    """Due waits by session, in the order they were claimed."""
    grouped: dict[str, list[SessionWait]] = {}
    for wait in waits:
        grouped.setdefault(wait.session_id, []).append(wait)
    return grouped


def _expired_line(wait: SessionWait) -> str:
    if wait.wake_prompt:
        return wait.wake_prompt
    if wait.kind in ("ci_status", "review"):
        return (
            f"No {wait.kind} result arrived for {wait.target} before the wait's deadline: read its "
            "current state (`github_pull_request` checks, `github_actions` runs) before deciding "
            "to wait again; a CI that never started may need the branch updated."
        )
    return f"Wait {wait.id} ({wait.kind} on {wait.target}) expired."


def wake_prompt_for(waits: Sequence[SessionWait]) -> str:
    """The one automatic turn's prompt for a session's due waits."""
    lines = [_expired_line(wait) for wait in waits]
    return "\n".join(lines) + "\nResuming execution."
