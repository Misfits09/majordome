"""How many children of one session run at once, however they were started.

Read-only children run freely. Those that edit or run commands take a lane: in a tree of their
own as many as the session's sandbox can take, in the shared tree one at a time, whether a
delegation is in the foreground or the background. Background children also share a bounded
number of places: one more waits for a place instead of being refused.
"""

from __future__ import annotations

import asyncio
import collections
import contextlib
from collections.abc import AsyncIterator, Hashable
from dataclasses import dataclass, field

MAX_BACKGROUND_RUNNING = 8


@dataclass
class _Session:
    isolated: asyncio.Semaphore
    shared: asyncio.Semaphore = field(default_factory=lambda: asyncio.Semaphore(1))
    background: asyncio.Semaphore = field(
        default_factory=lambda: asyncio.Semaphore(MAX_BACKGROUND_RUNNING)
    )
    users: int = 0


class SubagentLanes:
    def __init__(self) -> None:
        self._sessions: dict[Hashable, _Session] = {}
        self._started: collections.Counter[Hashable] = collections.Counter()

    @contextlib.asynccontextmanager
    async def _session(self, session: Hashable, writers: int) -> AsyncIterator[_Session]:
        lanes = self._sessions.get(session)
        if lanes is None:
            lanes = self._sessions[session] = _Session(asyncio.Semaphore(max(1, writers)))
        lanes.users += 1
        try:
            yield lanes
        finally:
            lanes.users -= 1
            if not lanes.users:
                del self._sessions[session]

    @contextlib.asynccontextmanager
    async def writer(self, session: Hashable, *, shared: bool, writers: int) -> AsyncIterator[None]:
        """A lane for a child that edits or runs commands."""
        async with self._session(session, writers) as lanes:
            async with lanes.shared if shared else lanes.isolated:
                yield

    def join_background(self, session: Hashable) -> bool:
        """Count one more background child, started or waiting; whether it has to wait. Counted
        at once, so several started in the same step are not all told they run."""
        self._started[session] += 1
        return self._started[session] > MAX_BACKGROUND_RUNNING

    def leave_background(self, session: Hashable) -> None:
        self._started[session] -= 1
        if not self._started[session]:
            del self._started[session]

    @contextlib.asynccontextmanager
    async def background(self, session: Hashable, *, writers: int) -> AsyncIterator[None]:
        """A place for a background child."""
        async with self._session(session, writers) as lanes:
            async with lanes.background:
                yield
