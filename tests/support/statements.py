"""What the application asks PostgreSQL, and how PostgreSQL would answer it."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any

import asyncpg
from sqlalchemy import event
from sqlalchemy.engine import Engine


@dataclass(frozen=True)
class Statement:
    sql: str
    arguments: tuple[Any, ...]

    @property
    def reads_history(self) -> bool:
        """A conversation read whole. (Naming the column to write it is no read.)"""
        return self.sql.lstrip().startswith("SELECT") and "conversation_history" in self.sql

    async def plan(self, connection: asyncpg.Connection) -> str:
        """How it runs where reading a whole table, or sorting all that matches, is the last resort,
        as on a large table. On the small ones of a test the planner prefers either, or not,
        depending on what other tests left and on when statistics were last gathered."""
        async with connection.transaction():
            await connection.execute("SET LOCAL enable_seqscan = off")
            await connection.execute("SET LOCAL enable_sort = off")
            rows = await connection.fetch(f"EXPLAIN {self.sql}", *self.arguments)
        return "\n".join(row[0] for row in rows)


@contextmanager
def recorded_statements() -> Iterator[list[Statement]]:
    """Every statement any engine of the process sends meanwhile."""
    seen: list[Statement] = []

    def record(_conn: Any, _cursor: Any, sql: str, arguments: Any, *_: Any) -> None:
        seen.append(Statement(sql, tuple(arguments) if isinstance(arguments, tuple) else ()))

    event.listen(Engine, "before_cursor_execute", record)
    try:
        yield seen
    finally:
        event.remove(Engine, "before_cursor_execute", record)
