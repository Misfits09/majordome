"""In-memory asynchronous event bus implementing EventBusProtocol.

Includes a bounded per-session replay history so a reconnecting client can resume from
the last event it applied instead of silently missing everything published while it was
disconnected. The history is bounded by *count*: it is a reconnect buffer, not an audit
log (durable per-turn traces are a separate concern).
"""

import asyncio
import bisect
import os
from collections import deque
from collections.abc import AsyncIterator, Callable

from pydantic import ConfigDict, TypeAdapter

from specifications.interfaces.event_payloads import PAYLOAD_TYPES
from specifications.interfaces.events import (
    SUBSCRIBER_QUEUE_SIZE,
    EventBusProtocol,
    SessionEvent,
    SubscriberQueue,
)

DEFAULT_HISTORY_SIZE = 2000


def _payload_validators() -> dict[object, TypeAdapter[object]]:
    strict = ConfigDict(extra="forbid")
    adapters: dict[object, TypeAdapter[object]] = {}
    for event_type, payload_type in PAYLOAD_TYPES.items():
        payload_type.__pydantic_config__ = strict
        adapters[event_type] = TypeAdapter(payload_type)
    return adapters


# Contract violations seen while ``MAJORDOME_VALIDATE_EVENTS`` is on. They are recorded rather than
# raised: a publisher failing inside a background turn would hang the test instead of
# failing it, so the test harness asserts this list is empty after every test.
CONTRACT_VIOLATIONS: list[str] = []


def validate_event(event: SessionEvent, validators: dict[object, TypeAdapter[object]]) -> None:
    adapter = validators.get(event.event_type)
    if adapter is None:
        CONTRACT_VIOLATIONS.append(f"no payload contract for event type {event.event_type!r}")
        return
    try:
        adapter.validate_python(event.payload)
    except Exception as err:
        first = str(err).splitlines()[:3]
        CONTRACT_VIOLATIONS.append(f"{event.event_type.value}: {' | '.join(first)}")


class AsyncIOEventBus(EventBusProtocol):
    """Broadcaster distributing session events to active WebSocket connections."""

    def __init__(self, history_size: int = DEFAULT_HISTORY_SIZE) -> None:
        self._subscribers: dict[str, set[SubscriberQueue]] = {}
        self._history: dict[str, deque[SessionEvent]] = {}
        self._last_seq: dict[str, int] = {}
        self._history_size = history_size
        self._lock = asyncio.Lock()
        # Off in production (it costs a validation per event); the test suite turns it on so
        # every published payload is checked against its contract.
        self._validators = _payload_validators() if os.getenv("MAJORDOME_VALIDATE_EVENTS") else None

    async def publish(self, event: SessionEvent) -> None:
        """Publish a session event to all connected subscriber queues.

        Assigns the session's next sequence number first, so subscribers and the replay
        history agree on ordering even when publishes interleave.
        """
        if self._validators is not None:
            validate_event(event, self._validators)
        async with self._lock:
            self._last_seq[event.session_id] = self._last_seq.get(event.session_id, 0) + 1
            event.seq = self._last_seq[event.session_id]
            history = self._history.setdefault(event.session_id, self._new_history())
            history.append(event)
            queues = list(self._subscribers.get(event.session_id, set()))

        for queue in queues:
            queue.offer(event)

    def _new_history(self) -> deque[SessionEvent]:
        return deque(maxlen=self._history_size)

    async def attach(self, session_id: str) -> None:
        """Prepare to serve ``session_id``; a no-op for a single-process bus."""

    def latest_seq(self, session_id: str) -> int:
        """Sequence number of the newest event published for this session."""
        return self._last_seq.get(session_id, 0)

    def replay_since(self, session_id: str, last_seq: int) -> tuple[list[SessionEvent], bool]:
        """Events published after ``last_seq``, plus whether the replay is continuous.

        Continuity fails when any event after ``last_seq`` is not held here (the buffer
        wrapped, this process started serving the session later, or a peer's message was
        lost), or when the client's cursor is *ahead* of this bus (the process restarted and
        lost its history). The caller must then refetch the session snapshot.
        """
        latest = self.latest_seq(session_id)
        if last_seq > latest:
            return [], False

        history = self._history.get(session_id) or ()
        events = [event for event in history if event.seq > last_seq]
        return events, len(events) == latest - last_seq

    def evict(self, session_id: str) -> None:
        """Drop a session's history and sequence counter (session deleted/archived)."""
        self._history.pop(session_id, None)
        self._last_seq.pop(session_id, None)

    def open_queue(
        self, session_id: str, *, maxsize: int = SUBSCRIBER_QUEUE_SIZE
    ) -> tuple[SubscriberQueue, Callable[[], None]]:
        queue = SubscriberQueue(maxsize=maxsize)
        self._subscribers.setdefault(session_id, set()).add(queue)

        def close() -> None:
            subscribers = self._subscribers.get(session_id)
            if subscribers is not None:
                subscribers.discard(queue)
                if not subscribers:
                    del self._subscribers[session_id]

        return queue, close

    async def subscribe(
        self,
        session_id: str,
        client_id: str | None = None,
    ) -> AsyncIterator[SessionEvent]:
        """Subscribe to real-time events for a specific session, until it falls behind."""
        queue, close = self.open_queue(session_id)
        try:
            while not queue.overflowed:
                yield await queue.get()
        finally:
            close()


def remember(history: deque[SessionEvent], event: SessionEvent) -> None:
    """Keep ``history`` in sequence order: a peer's event can arrive after a later one of ours."""
    if not history or history[-1].seq < event.seq:
        history.append(event)
        return
    if len(history) == history.maxlen:
        if event.seq < history[0].seq:
            return
        history.popleft()
    history.insert(bisect.bisect_right(history, event.seq, key=lambda held: held.seq), event)
