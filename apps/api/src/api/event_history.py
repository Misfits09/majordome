"""The latest events of each session, kept so that a client that lost its connection resumes.

They are a reconnect buffer and cost memory for every session the process serves, so a session
nobody watches is forgotten some minutes after its last event, and all of them together stay
within a budget. A client that comes back later reads the stored session instead, as it does after
a restart: ``AsyncIOEventBus.replay_since`` reports the gap. What a turn asked a person and nobody
answered yet outlives the rest: it is published once, and whoever opens the session is shown it from
here (``services/pending_gates.py``), days later if need be.
"""

from __future__ import annotations

import bisect
import time
from collections import OrderedDict, deque
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from api.services.pending_gates import open_requests
from specifications.interfaces.events import SessionEvent

IDLE_SECONDS = 600.0
# About one byte each for the ASCII text most payloads are.
MAX_TOTAL_CHARS = 64_000_000
# What an event takes beyond its text.
EVENT_OVERHEAD_CHARS = 500


def _chars(value: Any) -> int:
    if isinstance(value, str):
        return len(value)
    if isinstance(value, dict):
        return sum(_chars(key) + _chars(item) for key, item in value.items())
    if isinstance(value, list | tuple):
        return sum(_chars(item) for item in value)
    return 8


@dataclass
class _History:
    events: deque[tuple[SessionEvent, int]] = field(default_factory=deque)
    chars: int = 0
    used_at: float = 0.0


class EventHistories:
    """``watched`` says whether a client follows a session now."""

    def __init__(
        self,
        max_events: int,
        watched: Callable[[str], bool],
        *,
        idle_seconds: float = IDLE_SECONDS,
        max_total_chars: int = MAX_TOTAL_CHARS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._max_events = max_events
        self._watched = watched
        self._idle_seconds = idle_seconds
        self._max_total_chars = max_total_chars
        self._clock = clock
        # The least recently used first.
        self._histories: OrderedDict[str, _History] = OrderedDict()
        self._total_chars = 0

    def __contains__(self, session_id: object) -> bool:
        return session_id in self._histories

    def __len__(self) -> int:
        return len(self._histories)

    def open(self, session_id: str) -> _History:
        """Start keeping the session's events, or go on."""
        history = self._histories.setdefault(session_id, _History())
        history.used_at = self._clock()
        self._histories.move_to_end(session_id)
        return history

    def add(self, event: SessionEvent) -> None:
        """Keep ``event`` in sequence order: a peer's can arrive after a later one of ours."""
        history = self.open(event.session_id)
        events = history.events
        if len(events) == self._max_events:
            if event.seq < events[0][0].seq:
                return
            self._drop_oldest(history)
        size = EVENT_OVERHEAD_CHARS + _chars(event.payload)
        if not events or events[-1][0].seq < event.seq:
            events.append((event, size))
        else:
            index = bisect.bisect_right(events, event.seq, key=lambda held: held[0].seq)
            events.insert(index, (event, size))
        history.chars += size
        self._total_chars += size
        self._forget_idle()
        self._keep_within_budget(event.session_id)

    def since(self, session_id: str, last_seq: int) -> list[SessionEvent]:
        history = self._histories.get(session_id)
        if history is None:
            return []
        return [event for event, _ in history.events if event.seq > last_seq]

    def drop(self, session_id: str) -> None:
        history = self._histories.pop(session_id, None)
        if history is not None:
            self._total_chars -= history.chars

    def _forget(self, session_id: str) -> None:
        """Drop everything but the requests that still wait for a person."""
        history = self._histories[session_id]
        waiting = {event.seq for event in open_requests([event for event, _ in history.events])}
        if not waiting:
            self.drop(session_id)
            return
        kept = deque(held for held in history.events if held[0].seq in waiting)
        chars = sum(size for _, size in kept)
        self._total_chars -= history.chars - chars
        history.events, history.chars = kept, chars

    def _drop_oldest(self, history: _History) -> None:
        _, size = history.events.popleft()
        history.chars -= size
        self._total_chars -= size

    def _forget_idle(self) -> None:
        now = self._clock()
        while self._histories:
            session_id, history = next(iter(self._histories.items()))
            if now - history.used_at < self._idle_seconds:
                return
            if not self._watched(session_id):
                self._forget(session_id)
            if session_id in self._histories:
                self.open(session_id)  # Looked at again after as long.

    def _keep_within_budget(self, current: str) -> None:
        if self._total_chars <= self._max_total_chars:
            return
        for wanted in (False, True):  # Those a client follows go last.
            for session_id in list(self._histories):
                if self._total_chars <= self._max_total_chars:
                    return
                if session_id != current and self._watched(session_id) is wanted:
                    self._forget(session_id)
        history = self._histories[current]
        while history.events and self._total_chars > self._max_total_chars:
            self._drop_oldest(history)
