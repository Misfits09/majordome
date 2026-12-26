"""Stopping one turn, whatever it is doing when the person presses Stop.

A turn takes its own switch when it is accepted and keeps it until it ends. A Stop pressed while
the turn waits for its session, prepares its prompt or asks the model is therefore neither erased
by a later phase nor passed on to the turn that follows. A flag per session did both.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from contextlib import contextmanager
from weakref import WeakSet


class TurnStoppedError(Exception):
    """The turn was stopped before its work began."""


class TurnStop:
    """One turn's stop switch."""

    def __init__(self) -> None:
        self.stopped = False
        self._tasks: set[asyncio.Task[object]] = set()
        self._cancelled: set[asyncio.Task[object]] = set()

    def mark(self) -> None:
        """The turn ends as stopped, without interrupting the code that says so."""
        self.stopped = True

    def stop(self) -> bool:
        """Stop the turn; ``False`` when it was stopped already.

        A second Stop interrupts nothing: it would cut the clean-up the first one started, which
        writes what the agent had said.
        """
        if self.stopped:
            return False
        self.stopped = True
        for task in list(self._tasks):
            if not task.done():
                self._cancelled.add(task)
                task.cancel()
        return True

    def cancels(self, task: asyncio.Task[object]) -> None:
        """Cancel ``task`` when the turn is stopped (at once, if it was already)."""
        if self.stopped:
            task.cancel()
            return
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    @contextmanager
    def interrupts(self) -> Iterator[None]:
        """Within the block, a Stop interrupts the current task with ``TurnStoppedError``."""
        if self.stopped:
            raise TurnStoppedError
        task = asyncio.current_task()
        assert task is not None
        self._tasks.add(task)
        try:
            yield
        except BaseException:
            self._raise_if_cancelled(task)
            raise
        else:
            self._raise_if_cancelled(task)
        finally:
            self._tasks.discard(task)

    def _raise_if_cancelled(self, task: asyncio.Task[object]) -> None:
        """Turn this switch's own cancellation into ``TurnStoppedError``; one that came from
        elsewhere (the server stops) stays a cancellation."""
        if task not in self._cancelled:
            return
        self._cancelled.discard(task)
        if task.uncancel() == 0:
            raise TurnStoppedError from None


class TurnStops:
    """The switches of the turns this process has accepted, by session."""

    def __init__(self) -> None:
        # Weak: a switch lives as long as its turn holds it.
        self._sessions: dict[str, WeakSet[TurnStop]] = {}

    def register(self, session_id: str, switch: TurnStop) -> None:
        """Let a Stop of the session reach ``switch``'s turn, from now until that turn ends."""
        for idle in [known for known, switches in self._sessions.items() if not switches]:
            del self._sessions[idle]
        self._sessions.setdefault(session_id, WeakSet()).add(switch)

    def of(self, session_id: str) -> list[TurnStop]:
        return list(self._sessions.get(session_id, ()))
