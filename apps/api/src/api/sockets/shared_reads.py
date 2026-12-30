"""One read of a session per update, however many members of the organization have the page open."""

from __future__ import annotations

import asyncio
import time
from collections import OrderedDict
from typing import Any

from specifications.interfaces.events import SessionEvent
from specifications.interfaces.session import SessionRecord, SessionStoreProtocol

# The connections of a replica hear an update together. One that comes to it later reads again:
# the session may have been unshared meanwhile.
SHARED_FOR_SECONDS = 1.0


class SharedSessionReads:
    """The session each update is about, as stored after the update. Who may see it is each
    connection's own check."""

    def __init__(self, store: SessionStoreProtocol) -> None:
        self.store = store
        # By the event itself, which every connection gets; held here, so its id is its own.
        self._reads: OrderedDict[
            int, tuple[SessionEvent, float, asyncio.Task[SessionRecord | None]]
        ] = OrderedDict()

    async def session_of(
        self, event: SessionEvent, session_id: str, org_id: str
    ) -> SessionRecord | None:
        now = time.monotonic()
        while self._reads:
            key, (_, since, _task) = next(iter(self._reads.items()))
            if now - since < SHARED_FOR_SECONDS:
                break
            del self._reads[key]
        held = self._reads.get(id(event))
        if held is None:
            read = asyncio.ensure_future(
                self.store.get_session(session_id, org_id, include_history=False)
            )
            held = self._reads[id(event)] = (event, now, read)
        # One connection that closes meanwhile does not end the others' read.
        return await asyncio.shield(held[2])


def shared_session_reads(state: Any) -> SharedSessionReads:
    """The application's own, for the store it uses now."""
    reads = getattr(state, "shared_session_reads", None)
    if not isinstance(reads, SharedSessionReads) or reads.store is not state.session_store:
        reads = state.shared_session_reads = SharedSessionReads(state.session_store)
    return reads
