"""Numbering a replica's events and announcing them to the others, many in one transaction.

While one transaction is on its way the events published meanwhile wait together for the next, so
a replica commits as often as the database answers, however many turns stream. A session's counter
stays locked until its transaction commits and PostgreSQL delivers notifications in commit order:
every replica hears a session's events in the order they are numbered.
"""

from __future__ import annotations

import asyncio
import json
import time
from collections import Counter
from collections.abc import Awaitable, Callable
from contextvars import Context
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from specifications.interfaces.events import SessionEvent

MAX_BATCH_EVENTS = 256
WRITE_TIMEOUT_SECONDS = 10.0

# The rows are locked in one order by every replica, or two batches could wait for each other.
#
# The commit does not wait for the disk: a crash of the database server may lose the last counters,
# and :floor, the highest number this replica knows, keeps the next ones above what clients saw.
_NEXT_NUMBERS = text(
    """
    INSERT INTO session_event_counters (session_id, last_seq, updated_at)
    SELECT key, value::bigint + (CAST(:counts AS jsonb) ->> key)::bigint, :now
      FROM jsonb_each_text(CAST(:floors AS jsonb)) ORDER BY key
    ON CONFLICT (session_id) DO UPDATE
       SET last_seq = GREATEST(
               session_event_counters.last_seq
                   + (CAST(:counts AS jsonb) ->> EXCLUDED.session_id)::bigint,
               EXCLUDED.last_seq),
           updated_at = EXCLUDED.updated_at
    RETURNING session_id, last_seq, set_config('synchronous_commit', 'off', true)
    """
)


def _future() -> asyncio.Future[Any]:
    return asyncio.get_running_loop().create_future()


@dataclass(eq=False)
class Announcement:
    """An event on its way to the replicas."""

    event: SessionEvent
    message_id: str
    # Whether the event has its number, and its announcement (if it could be sent) is on its way.
    written: asyncio.Future[bool] = field(default_factory=_future)
    # Whether this replica is to hear it like the others, and deliver it then.
    announced: bool = False
    # Done when it has, or when it will not.
    heard: asyncio.Future[None] = field(default_factory=_future)


class EventWriter:
    """``write`` numbers and announces a batch of events in one transaction."""

    def __init__(
        self,
        write: Callable[[list[Announcement]], Awaitable[None]],
        failed: Callable[[Exception], None],
    ) -> None:
        self._write = write
        self._failed = failed
        self._waiting: list[Announcement] = []
        self._writing: asyncio.Task[None] | None = None

    async def send(self, announcement: Announcement) -> bool:
        """Write it with the next batch; ``False`` when the database did not take that one."""
        self._waiting.append(announcement)
        if self._writing is None:
            # In a context of its own: the batch is not the work of the organization that happened
            # to publish first.
            self._writing = asyncio.create_task(self._write_waiting(), context=Context())
        return await announcement.written

    async def _write_waiting(self) -> None:
        try:
            while self._waiting:
                batch = self._waiting[:MAX_BATCH_EVENTS]
                del self._waiting[:MAX_BATCH_EVENTS]
                written = False
                try:
                    async with asyncio.timeout(WRITE_TIMEOUT_SECONDS):
                        await self._write(batch)
                    written = True
                except Exception as err:
                    self._failed(err)
                finally:
                    for one in batch:
                        if not one.written.done():
                            one.written.set_result(written)
        finally:
            self._writing = None


async def number(session: AsyncSession, batch: list[Announcement], floors: dict[str, int]) -> None:
    """Give each event of ``batch`` the next number of its session. ``floors``: the highest number
    known here for each of those sessions."""
    counts = Counter(one.event.session_id for one in batch)
    rows = await session.execute(
        _NEXT_NUMBERS,
        {"counts": json.dumps(counts), "floors": json.dumps(floors), "now": int(time.time())},
    )
    following = {row.session_id: int(row.last_seq) - counts[row.session_id] for row in rows}
    for one in batch:
        following[one.event.session_id] += 1
        one.event.seq = following[one.event.session_id]
