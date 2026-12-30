"""The application's pool outlives its connections. Real PostgreSQL."""

from __future__ import annotations

import asyncio
import os

import pytest
from api.db.session import DatabaseSessionManager
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

URL = os.getenv("TEST_DATABASE_URL", "")
pytestmark = pytest.mark.skipif(not URL, reason="TEST_DATABASE_URL not configured")


async def _backend(session: AsyncSession) -> int:
    return int(await session.scalar(text("SELECT pg_backend_pid()")) or 0)


async def test_the_first_query_after_a_failover_succeeds() -> None:
    manager, other = DatabaseSessionManager(URL), DatabaseSessionManager(URL)
    async with manager.session() as first, manager.session() as second:
        backends = {await _backend(first), await _backend(second)}
    async with other.session() as session:
        for backend in backends:
            await session.execute(text("SELECT pg_terminate_backend(:pid)"), {"pid": backend})
    await asyncio.sleep(0.1)

    async with manager.session() as first, manager.session() as second:
        assert not backends & {await _backend(first), await _backend(second)}
    await manager.close()
    await other.close()


async def test_a_server_that_does_not_answer_is_given_up_and_the_pool_goes_on(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("MAJORDOME_DB_COMMAND_TIMEOUT_SECONDS", "1")
    monkeypatch.setenv("MAJORDOME_DB_POOL_SIZE", "1")
    monkeypatch.setenv("MAJORDOME_DB_MAX_OVERFLOW", "0")
    manager = DatabaseSessionManager(URL)
    async with asyncio.timeout(10):
        with pytest.raises(TimeoutError):
            async with manager.session() as session:
                await session.execute(text("SELECT pg_sleep(20)"))
        async with manager.session() as session:  # The pool's only connection is free again.
            assert await _backend(session)
    await manager.close()
