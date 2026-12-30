"""The one database connection on which a replica holds the locks of its sessions.

An advisory lock belongs to the connection that took it. With a connection per turn, turns that
wait for a person (for days, if nobody answers) used up the connections PostgreSQL accepts, and new
turns could not start. One connection holds any number of locks; when it is lost they all are, and
each holder has to take its own back (``generation`` says on which connection a lock was taken).
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator, Awaitable, Callable, Coroutine
from contextlib import asynccontextmanager
from typing import Any

import asyncpg

# ``InternalClientError``: what asyncpg raises when a connection breaks in the middle of its protocol.
DATABASE_ERRORS = (
    OSError,
    asyncpg.PostgresError,
    asyncpg.InterfaceError,
    asyncpg.InternalClientError,
    TimeoutError,
)
QUERY_TIMEOUT_SECONDS = 10.0
LEAVE_SECONDS = 2.0

_TRY_LOCK = "SELECT pg_try_advisory_lock(hashtextextended($1, 0))"
_UNLOCK = "SELECT pg_advisory_unlock(hashtextextended($1, 0))"
_WHO_AM_I = "SELECT pid, backend_start FROM pg_stat_activity WHERE pid = pg_backend_pid()"
_END_BACKEND = (
    "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE pid = $1 AND backend_start = $2"
)


class LockConnection:
    """Opened by its first user, closed after its last."""

    def __init__(self, connect: Callable[[], Awaitable[asyncpg.Connection]]) -> None:
        self._connect = connect
        self._connection: asyncpg.Connection | None = None
        self._lost = asyncio.Event()
        # asyncpg runs one query at a time on a connection.
        self._turn = asyncio.Lock()
        self._backend: tuple[int, Any] | None = None
        self._opened = 0
        self._users = 0
        self._queries: set[asyncio.Task[Any]] = set()

    @property
    def generation(self) -> int | None:
        """Which connection is open now, counted from the first; ``None`` when none is."""
        if self._connection is None or self._connection.is_closed():
            return None
        return self._opened

    @asynccontextmanager
    async def in_use(self) -> AsyncIterator[None]:
        self._users += 1
        try:
            yield
        finally:
            self._users -= 1
            if not self._users:
                await self._to_the_end(self._close_if_unused())

    async def try_lock(self, session_id: str) -> int | None:
        """The connection's generation when the lock was free, ``None`` when another has it."""
        attempt: asyncio.Task[int | None] = self._start(self._try_lock(session_id))
        try:
            return await asyncio.shield(attempt)
        except asyncio.CancelledError:
            # Whoever asked is gone, and the database may have said yes: nobody else would ever
            # give that lock back, since the connection stays open.
            self._start(self._undo(attempt, session_id))
            raise

    async def unlock(self, session_id: str, generation: int) -> None:
        """Give back a lock taken on connection ``generation``; it went with that connection."""
        await self._to_the_end(self._unlock(session_id, generation))

    async def until_lost(self, heartbeat_seconds: float) -> None:
        """Return once the open connection, asked every ``heartbeat_seconds``, is no more."""
        generation, lost = self.generation, self._lost
        while generation is not None and self.generation == generation:
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(lost.wait(), heartbeat_seconds)
            if lost.is_set():
                return
            await asyncio.shield(self._start(self._heartbeat(generation, heartbeat_seconds)))

    # -- one query at a time ---------------------------------------------------------------

    async def _heartbeat(self, generation: int, within: float) -> None:
        async with self._turn:
            if self.generation == generation and self._connection is not None:
                # Whatever went wrong, ``_fetch`` gave the connection up: the locks are taken again.
                with contextlib.suppress(Exception):
                    await self._fetch(self._connection, "SELECT 1", within=within)

    async def _try_lock(self, session_id: str) -> int | None:
        async with self._turn:
            connection = await self._open()
            row = await self._fetch(connection, _TRY_LOCK, session_id)
            return self._opened if row[0] else None

    async def _unlock(self, session_id: str, generation: int) -> None:
        async with self._turn:
            if self.generation == generation and self._connection is not None:
                with contextlib.suppress(*DATABASE_ERRORS):
                    await self._fetch(self._connection, _UNLOCK, session_id)

    async def _undo(self, attempt: asyncio.Task[int | None], session_id: str) -> None:
        with contextlib.suppress(*DATABASE_ERRORS):
            generation = await attempt
            if generation is not None:
                await self._unlock(session_id, generation)

    async def _open(self) -> asyncpg.Connection:
        if self._connection is not None and not self._connection.is_closed():
            return self._connection
        connection = await self._connect()
        try:
            if self._backend is not None:
                # A connection given up on here may still be open at the server, with its locks.
                await connection.execute(
                    _END_BACKEND, *self._backend, timeout=QUERY_TIMEOUT_SECONDS
                )
            row = await connection.fetchrow(_WHO_AM_I, timeout=QUERY_TIMEOUT_SECONDS)
        except BaseException:
            connection.terminate()
            raise
        lost = asyncio.Event()
        connection.add_termination_listener(lambda _connection: lost.set())
        self._connection, self._lost = connection, lost
        self._backend = (row["pid"], row["backend_start"]) if row is not None else None
        self._opened += 1
        return connection

    async def _fetch(
        self,
        connection: asyncpg.Connection,
        query: str,
        *args: Any,
        within: float = QUERY_TIMEOUT_SECONDS,
    ) -> Any:
        try:
            return await connection.fetchrow(query, *args, timeout=within)
        except BaseException:
            # What the server did is unknown: a lock may be held that nobody would release.
            connection.terminate()
            self._lost.set()
            self._connection = None
            raise

    async def _close_if_unused(self) -> None:
        async with self._turn:
            if self._users:
                return
            connection, self._connection = self._connection, None
            if connection is None:
                return
            try:
                await connection.close(timeout=2)
            except Exception:
                connection.terminate()
            else:
                self._backend = None

    # -- queries outlive whoever asked for them ----------------------------------------------

    def _start(self, query: Coroutine[Any, Any, Any]) -> asyncio.Task[Any]:
        task = asyncio.create_task(query)
        self._queries.add(task)
        task.add_done_callback(self._queries.discard)
        return task

    async def _to_the_end(self, query: Coroutine[Any, Any, None]) -> None:
        # Bounded: a turn that is stopped while the database is away does not wait for it.
        await asyncio.wait({self._start(query)}, timeout=LEAVE_SECONDS)
