"""Which session a sandbox belongs to, for the jobs that run outside any request.

The sandbox reaper and the snapshot before an idle pause know a session id and no organization,
and row-level security hides every row from a query that names none. They ask on the
schema-owner connection, which sees all organizations; without a database, the store is enough.
"""

from __future__ import annotations

from collections.abc import Sequence

from agent_core.subagent_worktree import cut_session_id, session_of_sandbox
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
    sandbox_ids: Sequence[str],
) -> set[str]:
    """Those of ``sandbox_ids`` the reaper must keep: a session's own, or that of a subagent
    whose session still exists (it may hold the only copy of its work). A failure raises: the
    caller must not read it as "deleted"."""
    if not sandbox_ids:
        return set()
    # The whole id too: a chat thread's session id can look like a subagent's.
    names = {sandbox_id: {sandbox_id, session_of_sandbox(sandbox_id)} for sandbox_id in sandbox_ids}
    cut = {name: start for name in sandbox_ids if (start := cut_session_id(name))}
    wanted = {name for candidates in names.values() for name in candidates if name}
    if admin_manager is None:
        found = {
            name
            for name in wanted
            if await store.get_session(name, include_history=False) is not None
        }
        # The store cannot be asked for a prefix: such a sandbox goes with its session's deletion.
        return {name for name in sandbox_ids if names[name] & found or name in cut}
    found, starts = await _known(admin_manager, wanted, set(cut.values()))
    return {name for name in sandbox_ids if names[name] & found or cut.get(name) in starts}


async def _known(
    admin_manager: DatabaseSessionManager, wanted: set[str], starts: set[str]
) -> tuple[set[str], set[str]]:
    """Those of ``wanted`` that are a session's id (or its shortened label), and those of
    ``starts`` some session's id starts with."""
    label = func.rtrim(func.substr(SessionModel.id, 1, _LABEL_CHARS), "_.-")
    async with admin_manager.session() as db:
        rows = await db.execute(
            select(SessionModel.id, label).where(
                or_(SessionModel.id.in_(wanted), label.in_(wanted))
            )
        )
        found = {value for row in rows.all() for value in row} & wanted
        known = {
            start
            for start in starts
            if await db.scalar(
                select(SessionModel.id)
                .where(SessionModel.id.startswith(start, autoescape=True))
                .limit(1)
            )
        }
        # A connection that row-level security still binds finds nothing: not "deleted" either.
        missing = len(found) < len(wanted) or len(known) < len(starts)
        if missing and (problem := await maintenance_problem(db)):
            raise MaintenanceAccessError(problem)
    return found, known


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
