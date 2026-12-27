"""Let a memory or a chunk have no vector, search chunks by their words, drop session summaries.

Revision ID: 094_recall_without_vectors
Revises: 093_model_call_estimates
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "094_recall_without_vectors"
down_revision: str | None = "093_model_call_estimates"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_VECTOR_TABLES = ("memories", "knowledge_chunks")


def upgrade() -> None:
    # Earlier releases stored a word-hash stand-in when no model answered. It is told apart by
    # having no negative component, which a model's vector of this size always has.
    op.execute(
        "CREATE FUNCTION pg_temp.models_vector(v vector) RETURNS vector LANGUAGE sql AS "
        "'SELECT CASE WHEN EXISTS (SELECT 1 FROM unnest(v::real[]) x WHERE x < 0) THEN v END'"
    )
    for table in _VECTOR_TABLES:
        op.execute(f"ALTER TABLE {table} ALTER COLUMN embedding DROP NOT NULL")
        # A rewrite, not an UPDATE: it reaches every organization's rows under forced
        # row-level security, which an UPDATE by the schema owner would not.
        op.execute(
            f"ALTER TABLE {table} ALTER COLUMN embedding TYPE vector(1536) "
            "USING pg_temp.models_vector(embedding)"
        )
    # The code cache holds the same stand-ins: deleted, they are embedded again when needed. Its
    # owner is bound by the forced policy too, so the force is lifted for the delete.
    op.execute("ALTER TABLE code_embeddings NO FORCE ROW LEVEL SECURITY")
    op.execute("DELETE FROM code_embeddings WHERE pg_temp.models_vector(embedding) IS NULL")
    op.execute("ALTER TABLE code_embeddings FORCE ROW LEVEL SECURITY")
    op.execute(
        "CREATE INDEX ix_knowledge_chunks_words ON knowledge_chunks "
        "USING gin (to_tsvector('simple', content))"
    )
    # Written after every turn and read by nothing.
    op.drop_table("session_summaries")


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS ix_knowledge_chunks_words")
    for table in _VECTOR_TABLES:
        # A rewrite again, for the same reason.
        op.execute(
            f"ALTER TABLE {table} ALTER COLUMN embedding TYPE vector(1536) "
            "USING COALESCE(embedding, array_fill(0, ARRAY[1536])::vector(1536))"
        )
        op.execute(f"ALTER TABLE {table} ALTER COLUMN embedding SET NOT NULL")
    op.create_table(
        "session_summaries",
        sa.Column(
            "session_id",
            sa.String(64),
            sa.ForeignKey("sessions.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column(
            "org_id",
            sa.String(64),
            sa.ForeignKey("organizations.id", ondelete="CASCADE"),
            nullable=False,
            index=True,
        ),
        sa.Column("summary", sa.Text(), nullable=False),
        sa.Column("embedding", sa.Text(), nullable=False),
        sa.Column("turn_start", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("turn_end", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("updated_at", sa.BigInteger(), nullable=False),
    )
    op.execute("ALTER TABLE session_summaries ALTER COLUMN embedding TYPE vector(1536) USING NULL")
    op.execute("ALTER TABLE session_summaries ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE session_summaries FORCE ROW LEVEL SECURITY")
    op.execute(
        "CREATE POLICY tenant_isolation_session_summaries ON session_summaries "
        "FOR ALL USING (org_id = current_setting('app.current_org_id', true))"
    )
