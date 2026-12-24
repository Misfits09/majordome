"""Waking whoever waits on a live run, on this replica or another.

A wake-up says only that the run's records changed: the waiter reads them again. One lost on the way
(a listener reconnecting) costs the time to the next poll, never an answer.
"""

from __future__ import annotations

import asyncio
import contextlib
import weakref
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from api.events_shared import PostgresEventBus

POLL_SECONDS = 3.0
_CONTROL = "live_run"


class LiveWake:
    def __init__(self, bus: Any) -> None:
        # Weak: the bus is the key this object is kept under.
        self._shared = weakref.ref(bus) if isinstance(bus, PostgresEventBus) else None
        self._waiting: dict[str, set[asyncio.Event]] = {}
        if isinstance(bus, PostgresEventBus):
            bus.on_control(_CONTROL, self._on_control)

    async def changed(self, run_id: str) -> None:
        self._wake(run_id)
        shared = self._shared() if self._shared is not None else None
        if shared is not None:
            await shared.publish_control(_CONTROL, {"run_id": run_id})

    @asynccontextmanager
    async def waiting(self, run_id: str) -> AsyncIterator[LiveWaiter]:
        """Follow the run from here on: a change made after this is entered is never missed."""
        event = asyncio.Event()
        self._waiting.setdefault(run_id, set()).add(event)
        try:
            yield LiveWaiter(event)
        finally:
            events = self._waiting.get(run_id, set())
            events.discard(event)
            if not events:
                self._waiting.pop(run_id, None)

    def _wake(self, run_id: str) -> None:
        for event in self._waiting.get(run_id, ()):
            event.set()

    async def _on_control(self, body: dict[str, Any]) -> None:
        self._wake(str(body.get("run_id") or ""))


class LiveWaiter:
    def __init__(self, event: asyncio.Event) -> None:
        self._event = event

    async def next(self) -> None:
        """Until the run changed since the last call, or it is time to look anyway."""
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(self._event.wait(), POLL_SECONDS)
        self._event.clear()


_wakes: weakref.WeakKeyDictionary[Any, LiveWake] = weakref.WeakKeyDictionary()


def wake_of(event_bus: Any) -> LiveWake:
    """The wake-ups that travel on ``event_bus``. Made at start-up, so this replica hears the
    others before it holds a connection."""
    known = _wakes.get(event_bus)
    if known is None:
        known = _wakes[event_bus] = LiveWake(event_bus)
    return known
