"""Keep a decision on its way to another replica, and say until when a wait is being watched.

An approval or an answer given on a replica that does not run the turn travels in a row of
``relayed_decisions``: it is as long as the person wrote it, and whichever replica deletes the
row first has the last word (the one running the turn takes it, the one that sent it withdraws
it). ``session_waits.watched_until`` is renewed by the process watching a wait; once it passes,
another one takes the watch over.

Revision ID: 092_relayed_decisions
Revises: 091_turn_lifecycle
Create Date: 2026-12-26 12:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision: str = "092_relayed_decisions"
down_revision: str | None = "091_turn_lifecycle"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "relayed_decisions"


def upgrade() -> None:
    op.add_column("session_waits", sa.Column("watched_until", sa.BigInteger(), nullable=True))
    op.create_table(
        _TABLE,
        sa.Column("id", sa.String(length=32), primary_key=True),
        sa.Column(
            "org_id",
            sa.String(length=64),
            sa.ForeignKey("organizations.id", ondelete="CASCADE"),
            nullable=False,
            index=True,
        ),
        sa.Column("body", sa.JSON().with_variant(JSONB(), "postgresql"), nullable=False),
        sa.Column("created_at", sa.BigInteger(), nullable=False),
    )
    if op.get_bind().dialect.name != "postgresql":
        return
    op.execute(f"ALTER TABLE {_TABLE} ENABLE ROW LEVEL SECURITY;")
    op.execute(f"ALTER TABLE {_TABLE} FORCE ROW LEVEL SECURITY;")
    op.execute(
        f"""
        CREATE POLICY tenant_isolation_{_TABLE} ON {_TABLE}
            FOR ALL
            USING (org_id = current_setting('app.current_org_id', true));
        """
    )


def downgrade() -> None:
    if op.get_bind().dialect.name == "postgresql":
        op.execute(f"DROP POLICY IF EXISTS tenant_isolation_{_TABLE} ON {_TABLE};")
    op.drop_table(_TABLE)
    op.drop_column("session_waits", "watched_until")
