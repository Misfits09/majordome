"""Migration 106 on a database in use, run by a schema owner that is no superuser: turns go on
writing while the indexes are built, replicas may start it together, one that was cut off is run
again, and going back keeps the tool calls recorded meanwhile."""

from __future__ import annotations

import asyncio
import json

import asyncpg
import pytest
from api.events_shared import asyncpg_dsn
from sqlalchemy import text

from tests.integration.test_ordinary_schema_owner import (
    ADMIN_URL,
    Database,
    MakeDatabase,
    make_database,
)
from tests.support.replicas import eventually

__all__ = ["make_database"]
pytestmark = pytest.mark.skipif(not ADMIN_URL, reason="ADMIN_DATABASE_URL not configured")


async def _seed(db: Database) -> None:
    await db.seed("organizations", id="o1", name="O", slug="o", settings={})
    await db.seed("users", id="u1", org_id="o1", email="u@example.com", name="U")
    await db.seed(
        "sessions", id="s1", org_id="o1", user_id="u1", title="before", source="web_ui",
        sandbox_status="running", conversation_history=[], metadata_json={},
    )  # fmt: skip
    await db.seed(
        "turn_traces", id="t1", org_id="o1", session_id="s1", status="running",
        tool_calls=[{"id": "c1"}], diff_paths=[], approvals=[], tokens={},
    )  # fmt: skip


async def test_turns_write_while_replicas_migrate_and_nothing_is_lost_on_the_way_back(
    make_database: MakeDatabase,
) -> None:
    db = await make_database(True)
    await db.alembic("upgrade", "105_people_access")
    await _seed(db)
    async with db.admin.session() as session:  # Left by a build that was cut off.
        await session.execute(text("CREATE INDEX ix_sessions_org_updated ON sessions (org_id)"))
        await session.execute(
            text(
                "UPDATE pg_index SET indisvalid = false "
                "WHERE indexrelid = 'ix_sessions_org_updated'::regclass"
            )
        )

    writer = await asyncpg.connect(asyncpg_dsn(db.admin.db_url or ""))
    other = await asyncpg.connect(asyncpg_dsn(db.admin.db_url or ""))
    try:
        writing = writer.transaction()
        await writing.start()
        await writer.execute("UPDATE sessions SET title = 'a turn at work' WHERE id = 's1'")
        await writer.execute("UPDATE turn_traces SET heartbeat_at = 1 WHERE id = 't1'")
        replicas = asyncio.gather(*(db.alembic("upgrade", "head") for _ in range(2)))

        async def building() -> bool:
            return bool(
                await other.fetchval(
                    "SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() "
                    "AND query LIKE 'CREATE INDEX%' AND wait_event_type = 'Lock'"
                )
            )

        await eventually(building, 30)
        # A build that locks the table makes this wait for it, and it waits for the writer.
        await other.execute(
            "UPDATE sessions SET updated_at = 2 WHERE id = 's1' AND false", timeout=3
        )
        await other.execute(
            'INSERT INTO turn_traces SELECT (jsonb_populate_record(t, \'{"id": "t2"}\')).* '
            "FROM turn_traces t WHERE id = 't1'",
            timeout=3,
        )
        await writing.commit()
        await asyncio.wait_for(replicas, 60)
        unusable = await other.fetchval("SELECT count(*) FROM pg_index WHERE NOT indisvalid")
        columns = await other.fetchval(
            "SELECT pg_get_indexdef('ix_sessions_org_updated'::regclass)"
        )
        assert unusable == 0 and "updated_at DESC" in columns

        for call in ("c2", "c3"):
            await other.execute(
                "INSERT INTO turn_tool_calls (trace_id, org_id, call) VALUES ('t1', 'o1', $1)",
                json.dumps({"id": call}),
            )
        await db.alembic("downgrade", "105_people_access")
        calls = json.loads(
            await other.fetchval("SELECT tool_calls FROM turn_traces WHERE id = 't1'")
        )
        assert [call["id"] for call in calls] == ["c1", "c2", "c3"]
        await db.alembic("upgrade", "head")
    finally:
        await writer.close()
        await other.close()
