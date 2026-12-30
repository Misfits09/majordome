"""Deleting the sessions nobody has used for a while: retention, and an administrator's clean-up.

Only a session at rest goes. One with a turn, a message to answer, an open wait, a background
subagent, an open mission run or a running sandbox stays however old it is, and is looked at again
at the next round. A shared one stays too, unless the organization says otherwise.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Iterable
from typing import Any

from sqlalchemy import exists, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from api.db.models import (
    MissionRunModel,
    SessionModel,
    SessionQueuedMessageModel,
    SessionWaitModel,
    SubagentRunModel,
    TurnTraceModel,
)
from api.db.store import TURN_STATUS_INTERRUPTED, TURN_STATUS_RUNNING, PostgresSessionStore
from api.services.accepted_turns import ACCEPTED, PENDING, AcceptedTurnStore
from api.services.session_purge import delete_session
from api.services.sharing import PUBLIC_LINK_KEY
from api.services.subagent_runs import get_subagent_run_store
from api.services.turn_resume import RESUME_WINDOW_SECONDS
from api.services.waits import get_wait_store
from specifications.interfaces.agent import SUBAGENT_RUN_ACTIVE
from specifications.interfaces.automation import OPEN_RUN_STATUSES
from specifications.interfaces.sandbox import SandboxDriverProtocol, SandboxStatus
from specifications.interfaces.session import (
    SessionStoreProtocol,
    owning_team_of,
    restriction_of,
    shared_teams_of,
)

logger = logging.getLogger(__name__)

CANDIDATES_PER_QUERY = 100
_RUNNING = (SandboxStatus.RUNNING, SandboxStatus.STARTING)


async def expire_sessions(
    state: Any, org_id: str, before: int, *, include_shared: bool, limit: int | None = None
) -> int:
    """Delete the organization's sessions at rest and unused since ``before`` (epoch seconds), at
    most ``limit``; how many. Each is a deletion of its own, and one that fails stops no other."""
    deleted = 0
    after = ""
    while limit is None or deleted < limit:
        candidates = await _unused(state.session_store, org_id, before, after)
        if not candidates:
            break
        for session_id in candidates:
            after = session_id
            try:
                deleted += await _expire(state, org_id, session_id, before, include_shared)
            except Exception:
                logger.exception("Session %s could not be deleted", session_id)
            if limit is not None and deleted >= limit:
                break
    return deleted


async def _unused(store: SessionStoreProtocol, org_id: str, before: int, after: str) -> list[str]:
    if not isinstance(store, PostgresSessionStore):
        everything = await store.list_sessions(tenant_org_id=org_id, limit=1_000_000)
        old = (r.session_id for r in everything if r.updated_at < before and r.session_id > after)
        return sorted(old)[:CANDIDATES_PER_QUERY]
    async with store.manager.session(tenant_org_id=org_id) as session:
        found = await session.scalars(
            select(SessionModel.id)
            .where(
                SessionModel.org_id == org_id,
                SessionModel.updated_at < before,
                SessionModel.id > after,
            )
            .order_by(SessionModel.id)
            .limit(CANDIDATES_PER_QUERY)
        )
        return list(found)


async def _expire(
    state: Any, org_id: str, session_id: str, before: int, include_shared: bool
) -> bool:
    driver: SandboxDriverProtocol | None = getattr(state, "sandbox_driver", None)
    # A terminal or a process may be at work there; the reaper pauses it once it is idle.
    if driver is not None and await driver.get_status(session_id) in _RUNNING:
        return False

    async def at_rest(session: AsyncSession, row: SessionModel) -> bool:
        if row.updated_at >= before or row.is_processing:
            return False
        if _is_shared(row.user_id, row.metadata_json) and not include_shared:
            return False
        return not await session.scalar(select(or_(*_what_goes_on(org_id, session_id))))

    if not isinstance(state.session_store, PostgresSessionStore) and not await _at_rest_in_memory(
        state, org_id, session_id, include_shared
    ):
        return False
    return await delete_session(state, org_id, session_id, at_rest)


def _is_shared(owner: str, metadata: Any) -> bool:
    """Whether anyone but its owner and the organization's administrators was given access."""
    known = metadata if isinstance(metadata, dict) else {}
    readers = getattr(restriction_of(known), "readers", ())
    return (
        any(known.get(key) for key in ("is_shared", "collaborators", PUBLIC_LINK_KEY))
        or bool(shared_teams_of(known) or owning_team_of(known))
        or any(reader != owner for reader in readers)
    )


def _what_goes_on(org_id: str, session_id: str) -> Iterable[Any]:
    def some(model: Any, *conditions: Any) -> Any:
        return exists().where(model.session_id == session_id, model.org_id == org_id, *conditions)

    resumable_since = int(time.time()) - RESUME_WINDOW_SECONDS
    yield some(TurnTraceModel, TurnTraceModel.status == TURN_STATUS_RUNNING)
    yield some(
        TurnTraceModel,
        TurnTraceModel.status == TURN_STATUS_INTERRUPTED,
        TurnTraceModel.ended_at >= resumable_since,
    )
    yield some(SessionQueuedMessageModel, SessionQueuedMessageModel.status.in_((PENDING, ACCEPTED)))
    yield some(SessionWaitModel, SessionWaitModel.status.in_(("waiting", "claimed")))
    yield some(SubagentRunModel, SubagentRunModel.status.in_(SUBAGENT_RUN_ACTIVE))
    yield some(MissionRunModel, MissionRunModel.status.in_(OPEN_RUN_STATUSES))


async def _at_rest_in_memory(
    state: Any, org_id: str, session_id: str, include_shared: bool
) -> bool:
    record = await state.session_store.get_session(session_id, tenant_org_id=org_id)
    if record is None or record.is_processing:
        return False
    shared = (
        record.is_shared
        or bool(record.collaborators)
        or _is_shared(record.tenant_user_id, record.metadata)
    )
    if shared and not include_shared:
        return False
    orchestrator = getattr(state, "orchestrator", None)
    if orchestrator is not None and orchestrator.is_running(session_id):
        return False
    waits = getattr(state, "wait_store", None) or get_wait_store(None)
    return not (
        await AcceptedTurnStore(None).has_work(org_id, session_id)
        or await waits.list_active_waits(session_id, org_id)
        or await get_subagent_run_store(None).list_active(org_id, session_id)
    )
