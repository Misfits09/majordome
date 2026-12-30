"""What is kept, and for how long.

- ``usage_events.daily_calls``: past the detailed window, the calls of a day are one row that
  stands for that many calls.
- ``code_embeddings.last_used_at``: those nothing has used for a while are deleted. When those
  stored before were last used is not known: they count as used at the upgrade.
- ``session_purges``: what deleted sessions left behind, until it is gone too.
- An HNSW index on the vectors of the knowledge bases. A search is narrowed to the collections a
  person may read, which finds everything it should only with the iterative scans of pgvector 0.8:
  before it there is no index, and searches read every vector as they did.

Revision ID: 112_retention
Revises: 110_stored_defaults
"""

from __future__ import annotations

import logging
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from api.db.online_indexes import build_indexes_online, drop_indexes_online
from sqlalchemy.dialects import postgresql

revision: str = "112_retention"
down_revision: str | None = "110_stored_defaults"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

logger = logging.getLogger("alembic.runtime.migration")

_PURGES = "session_purges"
_VECTORS = {
    "ix_knowledge_chunks_embedding": "knowledge_chunks USING hnsw (embedding vector_cosine_ops)"
}
_ITERATIVE_SCANS = (
    "SELECT string_to_array(regexp_replace(extversion, '[^0-9.].*', ''), '.')::int[] >= '{0,8}' "
    "FROM pg_extension WHERE extname = 'vector'"
)


def _index_vectors() -> None:
    if not op.get_context().as_sql and not op.get_bind().scalar(sa.text(_ITERATIVE_SCANS)):
        logger.warning(
            "The vector extension of this database is older than 0.8: knowledge base searches stay "
            "without an index. To add it, see 'pgvector' in doc/operate/hardening.md."
        )
        return
    # In this process alone: parallel workers share the memory through /dev/shm, of which a
    # container has 64 MB.
    op.execute("SET max_parallel_maintenance_workers = 0")
    op.execute("SET maintenance_work_mem = '256MB'")
    build_indexes_online(_VECTORS)
    op.execute("RESET maintenance_work_mem")
    op.execute("RESET max_parallel_maintenance_workers")


def upgrade() -> None:
    _index_vectors()
    op.add_column("usage_events", sa.Column("daily_calls", sa.Integer(), nullable=True))
    op.add_column(
        "code_embeddings",
        sa.Column(
            "last_used_at",
            sa.BigInteger(),
            nullable=False,
            server_default=sa.text("(extract(epoch FROM now()))::bigint"),
        ),
    )
    op.create_table(
        _PURGES,
        sa.Column("id", sa.String(length=64), primary_key=True),
        sa.Column(
            "org_id",
            sa.String(length=64),
            sa.ForeignKey("organizations.id", ondelete="CASCADE"),
            nullable=False,
            index=True,
        ),
        sa.Column("session_id", sa.String(length=64), nullable=False),
        sa.Column("workspaces", postgresql.JSONB(), nullable=False),
        sa.Column("snapshots", postgresql.JSONB(), nullable=False),
        sa.Column("files", postgresql.JSONB(), nullable=False),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("last_error", sa.Text(), nullable=False, server_default=""),
        sa.Column("created_at", sa.BigInteger(), nullable=False),
        sa.Column("next_attempt_at", sa.BigInteger(), nullable=False, index=True),
    )
    op.execute(f"ALTER TABLE {_PURGES} ENABLE ROW LEVEL SECURITY")
    op.execute(f"ALTER TABLE {_PURGES} FORCE ROW LEVEL SECURITY")
    op.execute(
        f"CREATE POLICY tenant_isolation_{_PURGES} ON {_PURGES} FOR ALL "
        "USING (org_id = current_setting('app.current_org_id', true))"
    )


def downgrade() -> None:
    drop_indexes_online(_VECTORS)
    op.drop_table(_PURGES)
    op.drop_column("code_embeddings", "last_used_at")
    op.drop_column("usage_events", "daily_calls")
