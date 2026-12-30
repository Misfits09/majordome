"""What deleted sessions left behind, written down until it is gone.

A session's row goes at once. Its workspaces, their snapshots and the bytes of its files are kept
elsewhere, by systems that can be down: they are listed in ``session_purges``, in the transaction
that deletes the session, and each is taken off the list once it is deleted. So a failure, a
restart or a replica that dies leaves an entry to try again, never something nobody knows of.
"""

from __future__ import annotations

import time
import uuid
from collections.abc import Sequence
from dataclasses import asdict, dataclass, replace
from typing import Any, ClassVar

from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from api.db.models import SessionPurgeModel
from api.db.session import DatabaseSessionManager
from api.services.attachment_retention import BlobName
from specifications.interfaces.sandbox import WorkspaceSnapshot

# How long whoever deletes the session, or claims the entry, has to do it before another tries.
ATTEMPT_SECONDS = 600
_FIRST_RETRY_SECONDS = 300
_LONGEST_RETRY_SECONDS = 86_400
_ERROR_CHARS = 500


@dataclass(frozen=True)
class Leftovers:
    """What is still to be deleted of a session that no longer exists."""

    id: str
    org_id: str
    session_id: str
    workspaces: tuple[str, ...] = ()
    snapshots: tuple[WorkspaceSnapshot, ...] = ()
    files: tuple[BlobName, ...] = ()
    attempts: int = 0
    next_attempt_at: int = 0
    last_error: str = ""

    @classmethod
    def of(
        cls,
        org_id: str,
        session_id: str,
        workspaces: Sequence[str],
        snapshots: Sequence[WorkspaceSnapshot],
        files: Sequence[BlobName],
    ) -> Leftovers:
        return cls(
            id=f"purge_{uuid.uuid4().hex}",
            org_id=org_id,
            session_id=session_id,
            workspaces=tuple(dict.fromkeys(workspaces)),
            snapshots=tuple(snapshots),
            files=tuple(sorted(set(files))),
            next_attempt_at=int(time.time()) + ATTEMPT_SECONDS,
        )

    @property
    def is_empty(self) -> bool:
        return not (self.workspaces or self.snapshots or self.files)


def _retry_delay(attempts: int) -> int:
    return int(min(_FIRST_RETRY_SECONDS * 2 ** min(attempts, 10), _LONGEST_RETRY_SECONDS))


def _contents(left: Leftovers) -> dict[str, Any]:
    return {
        "workspaces": list(left.workspaces),
        "snapshots": [asdict(snapshot) for snapshot in left.snapshots],
        "files": [list(name) for name in left.files],
    }


def write_down(session: AsyncSession, left: Leftovers) -> None:
    """Add the entry to the transaction that deletes the session."""
    session.add(
        SessionPurgeModel(
            id=left.id,
            org_id=left.org_id,
            session_id=left.session_id,
            created_at=int(time.time()),
            next_attempt_at=left.next_attempt_at,
            **_contents(left),
        )
    )


def _from_row(row: SessionPurgeModel) -> Leftovers:
    return Leftovers(
        id=row.id,
        org_id=row.org_id,
        session_id=row.session_id,
        workspaces=tuple(row.workspaces),
        snapshots=tuple(WorkspaceSnapshot(**raw) for raw in row.snapshots),
        files=tuple((sha256, name) for sha256, name in row.files),
        attempts=row.attempts,
        next_attempt_at=row.next_attempt_at,
        last_error=row.last_error,
    )


class PurgeLog:
    """The entries, in PostgreSQL; in the process without a database."""

    _MEMORY: ClassVar[dict[str, Leftovers]] = {}

    def __init__(self, db: DatabaseSessionManager | None) -> None:
        self._db = db

    def remember(self, left: Leftovers) -> None:
        """Without a database: the entry of a session deleted in this process."""
        self._MEMORY[left.id] = left

    async def settle(self, before: Leftovers, left: Leftovers, error: str, now: int) -> None:
        """Keep only what is still there: tried again later, later still after each failure."""
        if left.is_empty:
            if self._db is None:
                self._MEMORY.pop(left.id, None)
                return
            async with self._db.session(tenant_org_id=left.org_id) as session:
                await session.execute(
                    delete(SessionPurgeModel).where(
                        SessionPurgeModel.id == left.id, SessionPurgeModel.org_id == left.org_id
                    )
                )
            return
        attempts = before.attempts + 1 if error else before.attempts
        due = now + _retry_delay(attempts)
        if self._db is None:
            self._MEMORY[left.id] = replace(
                left, attempts=attempts, next_attempt_at=due, last_error=error
            )
            return
        async with self._db.session(tenant_org_id=left.org_id) as session:
            await session.execute(
                update(SessionPurgeModel)
                .where(SessionPurgeModel.id == left.id, SessionPurgeModel.org_id == left.org_id)
                .values(
                    attempts=attempts,
                    next_attempt_at=due,
                    last_error=error[:_ERROR_CHARS],
                    **_contents(left),
                )
            )

    async def claim_due(self, org_id: str, now: int, limit: int) -> list[Leftovers]:
        """The organization's entries whose time has come, for this replica alone."""
        until = now + ATTEMPT_SECONDS
        if self._db is None:
            due = [
                left
                for left in self._MEMORY.values()
                if left.org_id == org_id and left.next_attempt_at <= now
            ][:limit]
            for left in due:
                self._MEMORY[left.id] = replace(left, next_attempt_at=until)
            return due
        async with self._db.session(tenant_org_id=org_id) as session:
            rows = await session.scalars(
                select(SessionPurgeModel)
                .where(SessionPurgeModel.org_id == org_id, SessionPurgeModel.next_attempt_at <= now)
                .order_by(SessionPurgeModel.next_attempt_at)
                .limit(limit)
                .with_for_update(skip_locked=True)
            )
            claimed = []
            for row in rows:
                claimed.append(_from_row(row))
                row.next_attempt_at = until
            return claimed

    async def organizations_due(self, now: int) -> list[str]:
        """Those with an entry to try again; with a database, asked as the schema owner."""
        if self._db is None:
            return sorted({left.org_id for left in self._MEMORY.values()})
        async with self._db.session() as session:
            rows = await session.scalars(
                select(SessionPurgeModel.org_id)
                .where(SessionPurgeModel.next_attempt_at <= now)
                .distinct()
            )
            return sorted(rows)
