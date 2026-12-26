"""Locks, leader elections and the event bus reach the database as the application does."""

from __future__ import annotations

from typing import Any

import asyncpg
import pytest
from api.events_shared import asyncpg_dsn, connect_postgres


async def test_a_url_the_engine_accepts_is_read_the_same_way(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    asked: dict[str, Any] = {}

    async def connect(**arguments: Any) -> None:
        asked.update(arguments)

    monkeypatch.setattr(asyncpg, "connect", connect)

    await connect_postgres(
        asyncpg_dsn(
            "postgresql+asyncpg://app:not#a?real@db.invalid:6543/majordome"
            "?ssl=require&prepared_statement_cache_size=0"
        )
    )

    # ``ssl`` stays asyncpg's own argument, and nothing the engine keeps for itself leaks.
    assert asked.pop("timeout") > 0
    assert asked == {
        "host": "db.invalid",
        "port": 6543,
        "user": "app",
        "password": "not#a?real",
        "database": "majordome",
        "ssl": "require",
    }
