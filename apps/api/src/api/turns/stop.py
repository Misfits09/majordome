"""Stopping a session for good: what would start its work again goes first."""

from __future__ import annotations

from typing import Any

from api.services.queued_messages import QueuedMessageStore
from api.services.waits import WaitStoreProtocol, settle_waits
from specifications.interfaces.events import EventType, SessionEvent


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
    return withdrawn + await settle_waits(waits, session_id, org_id, status="cancelled")
