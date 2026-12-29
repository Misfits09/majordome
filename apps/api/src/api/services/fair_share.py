"""Work done for many organizations in rounds: side by side, bounded, and with a share for each, so
that one whose work hangs holds up only its own."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Iterable
from functools import partial

from fastapi import FastAPI

logger = logging.getLogger(__name__)

# (organization, what the work is on, the work)
Job = tuple[str, str, Callable[[], Awaitable[object]]]


class FairShare:
    def __init__(self, at_once: int, per_org: int) -> None:
        self._all = asyncio.Semaphore(at_once)
        self._per_org = per_org
        self._orgs: dict[str, asyncio.Semaphore] = {}
        # What is under way by its key: a round never starts again what an earlier one still does.
        self._under_way: dict[str, asyncio.Task[None]] = {}

    async def run(self, jobs: Iterable[Job], patience: float | None = None) -> None:
        """Do the jobs; return when they are over, or after ``patience`` seconds while the slow
        ones go on."""
        started = []
        for org_id, key, work in jobs:
            if key in self._under_way:
                continue
            task = asyncio.create_task(self._one(org_id, work))
            self._under_way[key] = task
            task.add_done_callback(partial(self._over, key))
            started.append(task)
        if started:
            await asyncio.wait(started, timeout=patience)

    def _over(self, key: str, _task: asyncio.Task[None]) -> None:
        self._under_way.pop(key, None)

    async def _one(self, org_id: str, work: Callable[[], Awaitable[object]]) -> None:
        share = self._orgs.setdefault(org_id, asyncio.Semaphore(self._per_org))
        # The organization's place first: its waiting work takes no place from the others.
        async with share, self._all:
            try:
                await work()
            except Exception:
                logger.exception("Work of organization %s failed", org_id)


def fair_share_of(app: FastAPI, name: str, at_once: int, per_org: int) -> FairShare:
    """The process's share by that name, made at its first use."""
    held = getattr(app.state, name, None)
    if not isinstance(held, FairShare):
        held = FairShare(at_once, per_org)
        setattr(app.state, name, held)
    return held
