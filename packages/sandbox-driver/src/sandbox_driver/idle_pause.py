"""Putting an idle sandbox to sleep, unless its session came back in the meantime."""

from __future__ import annotations

import asyncio
import logging
from abc import abstractmethod
from collections.abc import Awaitable, Callable, Mapping

from sandbox_driver.file_io import Runner
from sandbox_driver.sandbox_use import sandbox_use

logger = logging.getLogger(__name__)

# Whether a turn works in this session now, on any replica.
SessionActiveCheck = Callable[[str], Awaitable[bool]]


def latest_use(own: Mapping[str, float], others: Mapping[str, float] | None) -> dict[str, float]:
    """When each sandbox was last used, by this process or as the database tells."""
    activity = dict(own)
    for session_id, moment in (others or {}).items():
        activity[session_id] = max(moment, activity.get(session_id, moment))
    return activity


class IdlePauseMixin:
    """The last step of every driver's idle sweep."""

    # Set by the platform, which knows the turns of the other replicas.
    is_session_active: SessionActiveCheck | None = None
    _last_activity: dict[str, float]

    @abstractmethod
    def is_held(self, session_id: str) -> bool: ...

    @abstractmethod
    async def hibernate_sandbox(self, session_id: str) -> None: ...

    @abstractmethod
    def _lifecycle_lock(self, session_id: str) -> asyncio.Lock: ...

    @abstractmethod
    def _file_runner(self, session_id: str, *, is_activity: bool = True) -> Runner: ...

    @abstractmethod
    async def _before_idle_pause(self, session_id: str) -> None: ...

    async def _is_used_elsewhere(self, session_id: str) -> bool:
        """What the driver itself records about the use another replica makes of the sandbox."""
        return False

    async def _pause_if_idle(self, session_id: str, last_used: float) -> bool:
        """Stop the sandbox, unless it was used since ``last_used`` was read: the snapshot taken
        first can last minutes, and the sweep only knows what this process did."""
        await self._before_idle_pause(session_id)
        # A start waits for the lock, finds the sandbox stopped, and starts it again.
        async with self._lifecycle_lock(session_id):
            if await self._came_back(session_id, last_used):
                logger.info("Sandbox %s is in use again: not paused", session_id)
                return False
            await self.hibernate_sandbox(session_id)
        return True

    async def _came_back(self, session_id: str, last_used: float) -> bool:
        def used_here() -> bool:
            return self.is_held(session_id) or self._last_activity.get(session_id, 0) > last_used

        if used_here() or await self._is_used_elsewhere(session_id):
            return True
        if self.is_session_active is not None and await self.is_session_active(session_id):
            return True
        # One that does not answer has nobody at work in it.
        use = await sandbox_use(self._file_runner(session_id, is_activity=False))
        return used_here() or (use is not None and use.is_attended)
