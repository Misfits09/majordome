"""How many upstream git requests run at once: for each session, and for this process.

A slot is held until the pack has been streamed, which outlives the call that took it. It is
given back exactly once, whatever happens first: the end of the stream, a client that left, or a
request cancelled while it still waited.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from dataclasses import dataclass, field

import httpx


@dataclass
class _SessionLimit:
    semaphore: asyncio.Semaphore
    users: int = 0


@dataclass
class GatewaySlots:
    per_session: int
    per_process: int
    _process: asyncio.Semaphore = field(init=False)
    _sessions: dict[str, _SessionLimit] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self._process = asyncio.Semaphore(self.per_process)

    async def acquire(self, session_id: str) -> Slot:
        limit = self._sessions.setdefault(
            session_id, _SessionLimit(asyncio.Semaphore(self.per_session))
        )
        limit.users += 1
        slot = Slot(self, session_id, limit)
        try:
            await limit.semaphore.acquire()
            slot.holds_session = True
            await self._process.acquire()
            slot.holds_process = True
        except BaseException:
            slot.release()
            raise
        return slot

    def _give_back(self, slot: Slot) -> None:
        if slot.holds_process:
            self._process.release()
        if slot.holds_session:
            slot.limit.semaphore.release()
        slot.limit.users -= 1
        if not slot.limit.users:
            self._sessions.pop(slot.session_id, None)


@dataclass
class Slot:
    slots: GatewaySlots
    session_id: str
    limit: _SessionLimit
    holds_session: bool = False
    holds_process: bool = False
    _released: bool = False

    def release(self) -> None:
        if not self._released:
            self._released = True
            self.slots._give_back(self)


class UpstreamBody:
    """The forge's answer as it streams, holding its slot until ``release``."""

    def __init__(self, response: httpx.Response | None = None, slot: Slot | None = None) -> None:
        self._response = response
        self._slot = slot

    async def __aiter__(self) -> AsyncIterator[bytes]:
        if self._response is None:
            return
        try:
            async for chunk in self._response.aiter_raw():
                yield chunk
        finally:
            await self.release()

    async def release(self) -> None:
        try:
            if self._response is not None:
                await self._response.aclose()
        finally:
            if self._slot is not None:
                self._slot.release()
