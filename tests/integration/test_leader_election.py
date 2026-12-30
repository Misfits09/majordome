"""Exactly one replica runs a singleton workload, and another takes over.

Real PostgreSQL advisory locks; each ``LeaderElection`` is a separate "replica" holding its
own connection.
"""

from __future__ import annotations

import asyncio
import os
import uuid
from collections.abc import Callable

import asyncpg
import pytest
from api.events_shared import asyncpg_dsn
from api.services.cluster import LeaderElection

TEST_DB_URL = os.getenv("TEST_DATABASE_URL", "")

pytestmark = pytest.mark.skipif(not TEST_DB_URL, reason="TEST_DATABASE_URL not configured")


class _Cluster:
    """Counts how many replicas run the singleton at once; the answer must never exceed one."""

    def __init__(self) -> None:
        self.concurrent = 0
        self.peak = 0


class _Replica:
    """A workload that records when it is running and can be stopped like a Socket Mode handler."""

    def __init__(self, name: str, cluster: _Cluster) -> None:
        self.name = name
        self.running = False
        self.starts = 0
        self._cluster = cluster
        self._release = asyncio.Event()

    async def workload(self) -> None:
        self.running = True
        self.starts += 1
        self._cluster.concurrent += 1
        self._cluster.peak = max(self._cluster.peak, self._cluster.concurrent)
        self._release.clear()
        try:
            await self._release.wait()
        finally:
            self.running = False
            self._cluster.concurrent -= 1

    async def stop(self) -> None:
        self._release.set()


async def _eventually(condition: Callable[[], bool]) -> None:
    async with asyncio.timeout(5):
        while not condition():  # noqa: ASYNC110 - polling an arbitrary predicate
            await asyncio.sleep(0.02)


def _election(role: str) -> LeaderElection:
    return LeaderElection(asyncpg_dsn(TEST_DB_URL), role, poll_seconds=0.05, heartbeat_seconds=0.1)


async def test_only_one_replica_leads_and_a_standby_takes_over() -> None:
    role = f"test-role-{uuid.uuid4().hex}"
    cluster = _Cluster()
    first, second = _Replica("a", cluster), _Replica("b", cluster)
    task_a = asyncio.create_task(_election(role).run(first.workload, first.stop))
    await _eventually(lambda: first.running)
    task_b = asyncio.create_task(_election(role).run(second.workload, second.stop))

    await asyncio.sleep(0.4)
    assert first.running and not second.running

    task_a.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task_a
    await _eventually(lambda: second.running)
    assert not first.running
    assert cluster.peak == 1

    task_b.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task_b


async def test_a_dropped_connection_stops_the_workload_before_the_next_leader_starts() -> None:
    role = f"test-role-{uuid.uuid4().hex}"
    cluster = _Cluster()
    leader, standby = _Replica("a", cluster), _Replica("b", cluster)
    task_a = asyncio.create_task(_election(role).run(leader.workload, leader.stop))
    await _eventually(lambda: leader.running)

    admin = await asyncpg.connect(asyncpg_dsn(os.getenv("ADMIN_DATABASE_URL", TEST_DB_URL)))
    try:
        # Kill the leader's lock-holding session from outside, as a network partition would.
        await admin.execute(
            "SELECT pg_terminate_backend(pid) FROM pg_locks l JOIN pg_stat_activity a USING (pid) "
            "WHERE l.locktype = 'advisory' AND l.granted AND a.application_name = ''"
            "  AND a.pid <> pg_backend_pid() AND a.datname = current_database()"
        )
    finally:
        await admin.close()

    task_b = asyncio.create_task(_election(role).run(standby.workload, standby.stop))
    await _eventually(lambda: leader.starts + standby.starts >= 2)
    assert cluster.peak == 1

    for task in (task_a, task_b):
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task


@pytest.mark.parametrize("error", [asyncpg.InterfaceError, asyncpg.InternalClientError])
async def test_a_leader_whose_connection_breaks_inside_the_driver_leads_again(
    monkeypatch: pytest.MonkeyPatch, error: type[Exception]
) -> None:
    replica = _Replica("a", _Cluster())
    task = asyncio.create_task(
        _election(f"test-role-{uuid.uuid4().hex}").run(replica.workload, replica.stop)
    )
    await _eventually(lambda: replica.running)
    real_fetchval, broken = asyncpg.Connection.fetchval, True

    async def fetchval(self: asyncpg.Connection, *args: object, **kwargs: object) -> object:
        nonlocal broken
        if broken:
            broken = False
            raise error("connection is closed")
        return await real_fetchval(self, *args, **kwargs)

    monkeypatch.setattr(asyncpg.Connection, "fetchval", fetchval)
    await _eventually(lambda: replica.starts == 2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


async def test_a_workload_that_fails_is_tried_again_later_and_later_and_says_why(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    waits: list[float] = []
    real_sleep = asyncio.sleep

    async def sleep(seconds: float) -> None:
        waits.append(seconds)
        await real_sleep(0)

    monkeypatch.setattr("api.services.cluster.asyncio.sleep", sleep)
    tries = 0
    connected = asyncio.Event()

    async def workload() -> None:
        nonlocal tries
        tries += 1
        if tries < 4:
            raise RuntimeError("token revoked at wss://slack.test/?ticket=not-a-secret")
        connected.set()
        await asyncio.Event().wait()

    async def stop() -> None:
        return None

    election = LeaderElection(asyncpg_dsn(TEST_DB_URL), f"test-role-{uuid.uuid4().hex}")
    task = asyncio.create_task(election.run(workload, stop))
    async with asyncio.timeout(5):
        await connected.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert waits == [5.0, 10.0, 20.0]
    assert "token revoked" in caplog.text and "ticket" not in caplog.text
