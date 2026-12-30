"""All the session locks of a replica live on one database connection, and none is lost, stolen or
left behind for it. Real PostgreSQL."""

from __future__ import annotations

import asyncio
import os
import uuid
from collections.abc import AsyncIterator
from typing import Any

import asyncpg
import pytest
from api.events_shared import asyncpg_dsn
from api.services.cluster import ClusterSessionLocks

from tests.support.replicas import eventually

DSN = asyncpg_dsn(os.getenv("TEST_DATABASE_URL", ""))
pytestmark = pytest.mark.skipif(not DSN, reason="TEST_DATABASE_URL not configured")

_LOCK = "SELECT pg_try_advisory_lock(hashtextextended($1, 0))"


@pytest.fixture
async def database() -> AsyncIterator[asyncpg.Connection]:
    connection = await asyncpg.connect(DSN)
    yield connection
    await connection.close()


async def _lock_holders(database: asyncpg.Connection) -> list[int]:
    """The server processes that hold advisory locks in this database."""
    rows = await database.fetch(
        "SELECT DISTINCT l.pid FROM pg_locks l JOIN pg_database d ON d.oid = l.database "
        "WHERE l.locktype = 'advisory' AND l.granted AND d.datname = current_database() "
        "AND l.pid <> pg_backend_pid()"
    )
    return [row["pid"] for row in rows]


async def _is_locked(database: asyncpg.Connection, session_id: str) -> bool:
    return bool(
        await database.fetchval(
            "SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND granted "
            "AND ((classid::bigint << 32) | objid::bigint) = hashtextextended($1, 0)",
            session_id,
        )
    )


class _Turns:
    """Turns of different sessions, each holding its session's lock until told to end."""

    def __init__(self, locks: ClusterSessionLocks, count: int) -> None:
        self.sessions = [f"s-{uuid.uuid4().hex}" for _ in range(count)]
        self._inside = 0
        self.end = asyncio.Event()
        self._locks = locks
        self.tasks = [asyncio.create_task(self._run(sid)) for sid in self.sessions]

    async def _run(self, session_id: str) -> None:
        async with self._locks.lock(session_id):
            self._inside += 1
            await self.end.wait()

    async def all_inside(self) -> None:
        await eventually(lambda: self._inside == len(self.tasks), 20)


async def test_turns_waiting_for_a_person_hold_one_connection_and_survive_its_loss(
    database: asyncpg.Connection,
) -> None:
    turns = _Turns(ClusterSessionLocks(DSN, poll_seconds=0.05), 50)
    await turns.all_inside()
    (backend,) = await _lock_holders(database)

    # A failover: every turn gets its own lock back, on the next connection.
    await database.execute("SELECT pg_terminate_backend($1)", backend)

    async def on_another() -> bool:
        return await _lock_holders(database) not in ([], [backend])

    await eventually(on_another)
    await asyncio.sleep(0.5)
    assert len(await _lock_holders(database)) == 1
    assert not any(task.done() for task in turns.tasks)
    for session_id in turns.sessions:
        assert not await database.fetchval(_LOCK, session_id), "a peer could enter the session"

    turns.end.set()
    await asyncio.gather(*turns.tasks)
    for session_id in turns.sessions:
        assert await database.fetchval(_LOCK, session_id), "the lock outlived its turn"


async def test_a_turn_stopped_while_it_asks_for_its_lock_leaves_none_behind(
    database: asyncpg.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    locks = ClusterSessionLocks(DSN, poll_seconds=0.05)
    others = _Turns(locks, 1)  # Keeps the connection open: closing it would hide a leak.
    await others.all_inside()
    real_fetch = locks._shared._fetch

    async def slow(connection: asyncpg.Connection, query: str, *args: Any, **kwargs: Any) -> Any:
        row = await real_fetch(connection, query, *args, **kwargs)
        await asyncio.sleep(0.3)  # Granted by the server, and not yet known here.
        return row

    monkeypatch.setattr(locks._shared, "_fetch", slow)
    stopped = f"s-{uuid.uuid4().hex}"

    async def turn() -> None:
        async with locks.lock(stopped):
            raise AssertionError("it was stopped before")

    task = asyncio.create_task(turn())
    await asyncio.sleep(0.15)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await eventually(lambda: database.fetchval(_LOCK, stopped))
    others.end.set()
    await asyncio.gather(*others.tasks)


async def test_a_turn_starts_once_the_database_accepts_connections_again() -> None:
    locks = ClusterSessionLocks(DSN, poll_seconds=0.02)
    real_connect, refusals = locks._connect, 3

    async def connect() -> asyncpg.Connection:
        nonlocal refusals
        if refusals:
            refusals -= 1
            raise asyncpg.TooManyConnectionsError("sorry, too many clients already")
        return await real_connect()

    locks._connect = connect  # type: ignore[method-assign]
    async with asyncio.timeout(5), locks.lock(f"s-{uuid.uuid4().hex}"):
        assert refusals == 0


@pytest.mark.parametrize("error", [asyncpg.InternalClientError, RuntimeError])
async def test_a_turn_keeps_its_lock_whatever_error_its_connection_breaks_with(
    database: asyncpg.Connection, monkeypatch: pytest.MonkeyPatch, error: type[Exception]
) -> None:
    turns = _Turns(ClusterSessionLocks(DSN, poll_seconds=0.02, heartbeat_seconds=0.05), 2)
    await turns.all_inside()
    (backend,) = await _lock_holders(database)
    real_fetchrow, failures = asyncpg.Connection.fetchrow, 3  # A heartbeat, then each retake.

    async def fetchrow(self: asyncpg.Connection, query: str, *args: Any, **kwargs: Any) -> Any:
        nonlocal failures
        if failures and self is not database:
            failures -= 1
            raise error("got result for unknown protocol state 3")
        return await real_fetchrow(self, query, *args, **kwargs)

    monkeypatch.setattr(asyncpg.Connection, "fetchrow", fetchrow)

    async def both_taken_again() -> bool:
        return len(await _lock_holders(database)) == 1 and all(
            [await _is_locked(database, session_id) for session_id in turns.sessions]
        )

    await eventually(lambda: failures == 0)
    await eventually(both_taken_again)
    assert await _lock_holders(database) != [backend]
    assert not any(task.done() for task in turns.tasks)
    turns.end.set()
    await asyncio.gather(*turns.tasks)
