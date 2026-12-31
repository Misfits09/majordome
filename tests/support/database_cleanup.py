"""Empty the disposable test database: all of it once per run, the test tenants before each test.

One connection, kept for the run on an event loop of its own, and one statement per clean: opening
an engine and sending a DELETE per table before every test cost more than most tests themselves.
"""

from __future__ import annotations

import asyncio
from collections.abc import Sequence

import asyncpg
from sqlalchemy.engine import make_url

# Rows a test left under a name of its own choosing would be found by the next run.
_EMPTY_EVERYTHING = """
DO $$
DECLARE names text;
BEGIN
    SELECT string_agg(format('%I', tablename), ', ') INTO names
      FROM pg_tables WHERE schemaname = 'public' AND tablename <> 'alembic_version';
    IF names IS NOT NULL THEN
        EXECUTE 'TRUNCATE ' || names || ' CASCADE';
    END IF;
END $$
"""

# Read from the catalogue each time, so a table a test created is covered like the others.
_DELETE_TENANT_ROWS = """
DO $$
DECLARE name text;
BEGIN
    FOR name IN
        SELECT c.table_name
          FROM information_schema.columns c
          JOIN information_schema.tables t USING (table_schema, table_name)
         WHERE c.table_schema = 'public' AND c.column_name = 'org_id'
           AND t.table_type = 'BASE TABLE' AND c.table_name <> 'organizations'
         ORDER BY c.table_name
    LOOP
        EXECUTE format('DELETE FROM %I WHERE org_id = ANY($1)', name) USING {orgs};
    END LOOP;
END $$
"""

_DELETE_UNFINISHED_WORK = """
DELETE FROM session_queued_messages;
DELETE FROM session_waits;
DELETE FROM missions;
"""


def database_of(url: str) -> tuple[str, int, str]:
    """The server and database a URL names, whoever connects to it."""
    parsed = make_url(url)
    host = parsed.host or str(parsed.query.get("host", ""))
    if host in ("", "127.0.0.1", "::1"):
        host = "localhost"
    return host, parsed.port or 5432, parsed.database or ""


class Cleaner:
    def __init__(self, admin_url: str) -> None:
        self._dsn = admin_url.replace("+asyncpg", "")
        self._loop = asyncio.new_event_loop()
        self._connection: asyncpg.Connection | None = None

    def _run(self, statement: str) -> None:
        async def execute() -> None:
            if self._connection is None or self._connection.is_closed():
                self._connection = await asyncpg.connect(self._dsn, timeout=10)
            await self._connection.execute(statement, timeout=60)

        self._loop.run_until_complete(execute())

    def empty_everything(self) -> None:
        self._run(_EMPTY_EVERYTHING)

    def delete_unfinished_work(self) -> None:
        self._run(_DELETE_UNFINISHED_WORK)

    def delete_tenants(self, orgs: Sequence[str]) -> None:
        names = ", ".join("'" + org.replace("'", "''") + "'" for org in orgs)
        self._run(_DELETE_TENANT_ROWS.format(orgs=f"ARRAY[{names}]::text[]"))

    def close(self) -> None:
        if self._connection is not None and not self._connection.is_closed():
            self._loop.run_until_complete(self._connection.close(timeout=5))
        self._loop.close()
