"""Migration 112 on a database in use, run by a schema owner that is no superuser."""

from __future__ import annotations

import pytest
from sqlalchemy import text

from tests.integration.test_ordinary_schema_owner import (
    ADMIN_URL,
    Database,
    MakeDatabase,
    make_database,
)

__all__ = ["make_database"]
pytestmark = pytest.mark.skipif(not ADMIN_URL, reason="ADMIN_DATABASE_URL not configured")

BEFORE = "110_stored_defaults"
_ROWS = "SELECT id, cost_usd FROM usage_events"


async def _all(db: Database, statement: str) -> list[tuple[object, ...]]:
    async with db.admin.session() as session:
        return [tuple(row) for row in await session.execute(text(statement))]


async def test_what_was_stored_is_kept_and_counts_as_used_there_and_back(
    make_database: MakeDatabase,
) -> None:
    db = await make_database(True)
    await db.alembic("upgrade", BEFORE)
    vector = [1.0] + [0.0] * 1535
    await db.seed("organizations", id="o1", name="O", slug="o", settings={})
    await db.seed("knowledge_bases", id="k1", org_id="o1", name="K")
    await db.seed("knowledge_documents", id="d1", org_id="o1", kb_id="k1", title="D")
    await db.seed("knowledge_chunks", id="c1", org_id="o1", kb_id="k1", doc_id="d1",
                  embedding=vector)  # fmt: skip
    await db.seed("usage_events", id="use_1", org_id="o1", cost_usd=2.5, prompt_tokens=1,
                  completion_tokens=1)  # fmt: skip
    await db.seed("code_embeddings", id="e1", org_id="o1", embedding=vector, created_at=1)

    await db.alembic("upgrade", "head")

    assert await _all(db, _ROWS) == [("use_1", 2.5)]
    recent = "SELECT id FROM code_embeddings WHERE last_used_at > extract(epoch FROM now()) - 600"
    assert await _all(db, recent) == [("e1",)]
    # What the previous version, still running during the upgrade, goes on writing.
    await db.seed("knowledge_bases", id="k2", org_id="o1", name="K2", vector_index="any")
    valid = "SELECT indisvalid FROM pg_index WHERE indexrelid = 'ix_knowledge_chunks_embedding'"
    assert await _all(db, valid + "::regclass") == [(True,)]

    await db.alembic("downgrade", BEFORE)
    assert await _all(db, _ROWS) == [("use_1", 2.5)]
    await db.alembic("upgrade", "head")
    assert await _all(db, _ROWS) == [("use_1", 2.5)]


async def test_a_database_whose_vector_extension_is_old_is_upgraded_and_told_so(
    make_database: MakeDatabase,
) -> None:
    db = await make_database(True)
    # What a newer image finds: its library is new, the extension of the database is not.
    async with db.admin.session() as session:
        await session.execute(
            text("UPDATE pg_extension SET extversion = '0.7.4' WHERE extname = 'vector'")
        )

    logged = await db.alembic("upgrade", "head")

    assert "older than 0.8" in logged and "doc/operate/hardening.md" in logged
    built = "SELECT to_regclass('ix_knowledge_chunks_embedding') IS NOT NULL"
    assert await _all(db, built) == [(False,)]
