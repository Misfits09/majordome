"""Live mission runs: the connection of a run's caller, and the calls the agent makes to it.

Revision ID: 084_live_mission_runs
Revises: 083_mission_run_credentials
Create Date: 2026-12-24 18:00:00.000000

A row of ``mission_live_runs`` exists from the ticket on, before the run itself. ``mission_live_calls``
keeps what the agent asked of the caller until the run is forgotten, so a lost connection or another
replica loses no call and no answer.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision: str = "084_live_mission_runs"
down_revision: str | None = "083_mission_run_credentials"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLES = ("mission_live_runs", "mission_live_calls")


def _json() -> sa.types.TypeEngine[object]:
    return sa.JSON().with_variant(JSONB(), "postgresql")


def _tenant() -> sa.Column[str]:
    return sa.Column(
        "org_id",
        sa.String(length=64),
        sa.ForeignKey("organizations.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )


def upgrade() -> None:
    op.create_table(
        "mission_live_runs",
        sa.Column("run_id", sa.String(length=64), primary_key=True),
        _tenant(),
        sa.Column(
            "mission_id",
            sa.String(length=64),
            sa.ForeignKey("missions.id", ondelete="CASCADE"),
            nullable=False,
            index=True,
        ),
        sa.Column("state", sa.String(length=16), nullable=False, index=True),
        sa.Column("details", _json(), nullable=False),
        sa.Column("seen_at", sa.BigInteger(), nullable=False),
        sa.Column("changed_at", sa.BigInteger(), nullable=False),
    )
    op.create_table(
        "mission_live_calls",
        sa.Column("id", sa.String(length=64), primary_key=True),
        _tenant(),
        sa.Column(
            "run_id",
            sa.String(length=64),
            sa.ForeignKey("mission_live_runs.run_id", ondelete="CASCADE"),
            nullable=False,
            index=True,
        ),
        sa.Column("kind", sa.String(length=16), nullable=False),
        sa.Column("name", sa.String(length=255), nullable=False),
        sa.Column("arguments", _json(), nullable=False),
        sa.Column("state", sa.String(length=16), nullable=False),
        sa.Column("output", sa.Text(), nullable=False, server_default=""),
        sa.Column("is_error", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("created_at", sa.BigInteger(), nullable=False),
    )
    if op.get_bind().dialect.name != "postgresql":
        return
    for table in _TABLES:
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY;")
        op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY;")
        op.execute(
            f"""
            CREATE POLICY tenant_isolation_{table} ON {table}
                FOR ALL
                USING (org_id = current_setting('app.current_org_id', true));
            """
        )


def downgrade() -> None:
    for table in reversed(_TABLES):
        if op.get_bind().dialect.name == "postgresql":
            op.execute(f"DROP POLICY IF EXISTS tenant_isolation_{table} ON {table};")
        op.drop_table(table)
