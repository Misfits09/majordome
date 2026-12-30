"""Stopping a session's work, from any transport: what would start it again goes first."""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from typing import Any

from api.db.session import current_tenant_org_id
from api.services.accepted_turns import AcceptedTurnStore
from api.services.background_subagents import running_subagents
from api.services.goals import pause_goal
from api.services.queued_messages import QueuedMessageStore
from api.services.waits import WaitStoreProtocol, get_wait_store, settle_waits
from api.turns.continuation import get_goal_store
from specifications.interfaces.events import EventType, SessionEvent
from specifications.interfaces.session import SessionStoreProtocol

logger = logging.getLogger(__name__)


async def withdraw_what_follows(
    *,
    db_mgr: Any,
    orchestrator: Any,
    event_bus: Any,
    waits: WaitStoreProtocol,
    org_id: str,
    session_id: str,
) -> int:
    """Withdraw the session's queued messages and cancel its open waits; how many there were.

    Called before the turn is cancelled, since an ending turn starts whatever is still queued."""
    queued = QueuedMessageStore(db_mgr)
    withdrawn = 0
    for message in await queued.pending(org_id, session_id):
        if not await queued.cancel(org_id, session_id, message.id):
            continue
        withdrawn += 1
        orchestrator.withdraw_steering(session_id, message.id)
        await event_bus.publish(
            SessionEvent(
                session_id=session_id,
                event_type=EventType.MESSAGE_CANCELLED,
                payload={"message_id": message.id},
            )
        )
    withdrawn += await settle_waits(waits, session_id, org_id, status="cancelled")
    await pause_goal(get_goal_store(db_mgr), event_bus, session_id, org_id)
    if await AcceptedTurnStore(db_mgr).is_expected(org_id, session_id):
        # A turn about to begin, which nothing shows as running yet.
        await orchestrator.cancel_turn(session_id)
        withdrawn += 1
    return withdrawn


def stop_recorder(db_mgr: Any, sessions: SessionStoreProtocol) -> Callable[[str], Awaitable[None]]:
    """What the orchestrator awaits before it stops a session's turns (``record_stop``)."""

    async def record(session_id: str) -> None:
        org_id = current_tenant_org_id.get()
        if not org_id:
            session = await sessions.get_session(session_id, include_history=False)
            if session is None:
                raise LookupError(f"No session {session_id} in this context")
            org_id = session.tenant_org_id
        await AcceptedTurnStore(db_mgr).stop(org_id, session_id)

    return record


async def stop_turn(state: Any, org_id: str, session_id: str) -> None:
    """A person stops the turn, from the cockpit or the API. What they queued runs next, but the
    waits go, first: one that ended a moment later would start the work again."""
    db_mgr = getattr(state, "db_manager", None)
    waits = getattr(state, "wait_store", None) or get_wait_store(db_mgr)
    await settle_waits(waits, session_id, org_id, status="cancelled")
    # A session that was waiting has no turn whose end would say its long task is over.
    await pause_goal(get_goal_store(db_mgr), state.event_bus, session_id, org_id)
    await state.orchestrator.cancel_turn(session_id)
    payload: dict[str, Any] = {"status": "cancelled", "message": "Turn interrupted by user."}
    if left := await _left_running(db_mgr, org_id, session_id):
        payload["background_subagents"] = left
    await state.event_bus.publish(
        SessionEvent(session_id=session_id, event_type=EventType.STATUS_CHANGED, payload=payload)
    )


async def subagents_left_running(db_mgr: Any, org_id: str, session_id: str) -> list[str]:
    """What a Stop from a chat platform names: the role of each."""
    return [run["role"] for run in await _left_running(db_mgr, org_id, session_id)]


async def _left_running(db_mgr: Any, org_id: str, session_id: str) -> list[dict[str, str]]:
    """The background subagents a Stop leaves running, for its notice to name."""
    try:
        runs = await running_subagents(db_mgr, org_id, session_id)
    except Exception:
        logger.warning("Could not list the subagents of %s", session_id, exc_info=True)
        return []
    return [{"subagent_id": run.subagent_id, "role": run.role} for run in runs]
