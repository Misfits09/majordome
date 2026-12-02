"""External harnesses: agents that run through the Claude Code or Codex CLI.

``agent_personas.harness`` holds an agent's harness spec (``null``: the native loop);
``provider_credentials`` gains ``terms_ack`` (the responsibility notice a member accepted for a
subscription) and ``quota`` (what the subscription had left when its CLI last reported it);
``harness_runners`` are members' own runners (their machine or VM running the CLI with their
own sign-in), each authenticated by a token whose hash only is stored.

Revision ID: 074_external_harnesses
Revises: 073_external_sources
Create Date: 2026-12-01 12:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision: str = "074_external_harnesses"
down_revision: str | None = "073_external_sources"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_RUNNERS = "harness_runners"


def _json() -> sa.types.TypeEngine[object]:
    return sa.JSON().with_variant(JSONB(), "postgresql")


def upgrade() -> None:
    op.add_column("agent_personas", sa.Column("harness", _json(), nullable=True))
    op.add_column("provider_credentials", sa.Column("terms_ack", _json(), nullable=True))
    op.add_column("provider_credentials", sa.Column("quota", _json(), nullable=True))
    op.create_table(
        _RUNNERS,
        sa.Column("id", sa.String(length=64), primary_key=True),
        sa.Column(
            "org_id",
            sa.String(length=64),
            sa.ForeignKey("organizations.id", ondelete="CASCADE"),
            nullable=False,
            index=True,
        ),
        sa.Column(
            "user_id",
            sa.String(length=64),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=False,
            index=True,
        ),
        sa.Column("name", sa.String(length=100), nullable=False),
        sa.Column("secret_hash", sa.String(length=64), nullable=False),
        sa.Column("version", sa.String(length=40), nullable=False, server_default=""),
        sa.Column("capabilities", _json(), nullable=True),
        sa.Column("isolation", sa.String(length=20), nullable=False, server_default="container"),
        sa.Column("connected_replica", sa.String(length=100), nullable=False, server_default=""),
        sa.Column("last_seen_at", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("created_at", sa.BigInteger(), nullable=False),
        sa.Column("revoked_at", sa.BigInteger(), nullable=True),
    )
    if op.get_bind().dialect.name != "postgresql":
        return
    op.execute(f"ALTER TABLE {_RUNNERS} ENABLE ROW LEVEL SECURITY;")
    op.execute(f"ALTER TABLE {_RUNNERS} FORCE ROW LEVEL SECURITY;")
    op.execute(
        f"""
        CREATE POLICY tenant_isolation_{_RUNNERS} ON {_RUNNERS}
            FOR ALL
            USING (org_id = current_setting('app.current_org_id', true));
        """
    )


def downgrade() -> None:
    if op.get_bind().dialect.name == "postgresql":
        op.execute(f"DROP POLICY IF EXISTS tenant_isolation_{_RUNNERS} ON {_RUNNERS};")
    op.drop_table(_RUNNERS)
    op.drop_column("provider_credentials", "quota")
    op.drop_column("provider_credentials", "terms_ack")
    op.drop_column("agent_personas", "harness")
