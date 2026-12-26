"""Which session a sandbox belongs to, for the jobs that run outside any request.

The sandbox reaper and the snapshot before an idle pause know a session id and no organization,
and row-level security hides every row from a query that names none. They ask on the
schema-owner connection, which sees all organizations; without a database, the store is enough.
"""

from __future__ import annotations

from collections.abc import Sequence

from sqlalchemy import func, or_, select

from api.db.maintenance import MaintenanceAccessError, maintenance_problem
from api.db.models import SessionModel
from api.db.session import DatabaseSessionManager
from specifications.interfaces.session import SessionStoreProtocol

# A Kubernetes label holds 63 characters of a session id: a sandbox found after a restart may
# only be known by those.
_LABEL_CHARS = 63


async def live_sessions(
    admin_manager: DatabaseSessionManager | None,
    store: SessionStoreProtocol,
    session_ids: Sequence[str],
) -> set[str]:
    """Those of ``session_ids`` whose session still exists, in one query. A failure raises:
    the caller must not read it as "deleted"."""
    if not session_ids:
        return set()
    if admin_manager is None:
        return {
            session_id
            for session_id in session_ids
            if await store.get_session(session_id, include_history=False) is not None
        }
    wanted = list(session_ids)
    label = func.rtrim(func.substr(SessionModel.id, 1, _LABEL_CHARS), "_.-")
    async with admin_manager.session() as db:
        rows = await db.execute(
            select(SessionModel.id, label).where(
                or_(SessionModel.id.in_(wanted), label.in_(wanted))
            )
        )
        found = {value for row in rows.all() for value in row} & set(wanted)
        # A connection that row-level security still binds finds nothing: not "deleted" either.
        if len(found) < len(set(wanted)) and (problem := await maintenance_problem(db)):
            raise MaintenanceAccessError(problem)
    return found


async def session_organization(
    admin_manager: DatabaseSessionManager | None,
    store: SessionStoreProtocol,
    session_id: str,
) -> str | None:
    """The organization of ``session_id``, or ``None`` when there is no such session."""
    if admin_manager is None:
        record = await store.get_session(session_id, include_history=False)
        return record.tenant_org_id if record is not None else None
    async with admin_manager.session() as db:
        found = await db.execute(select(SessionModel.org_id).where(SessionModel.id == session_id))
        return found.scalar_one_or_none()
