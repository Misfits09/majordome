"""Runs that wait for their turn, and calls whose run has not started yet.

Revision ID: 098_mission_run_queue
Revises: 094_recall_without_vectors
Create Date: 2026-12-29 10:00:00.000000

``mission_delayed_runs`` also keeps the runs that wait for another one to end: ``queued_at`` (epoch
nanoseconds, their order; 0 for a run that waits for a time) and the ``session_id`` they will work
in. ``webhook_deliveries.state`` tells a delivery whose run started from one whose start is not
known to have worked, which may be taken again. ``missions.follows_deployment`` tells a built-in
mission nobody changed from one whose triggers are a person's. All only add columns, so the tables'
policies and rows stay as they are.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "098_mission_run_queue"
down_revision: str | None = "094_recall_without_vectors"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "mission_delayed_runs",
        sa.Column("session_id", sa.String(length=64), nullable=False, server_default=""),
    )
    op.add_column(
        "mission_delayed_runs",
        sa.Column("queued_at", sa.BigInteger(), nullable=False, server_default="0"),
    )
    op.add_column(
        "webhook_deliveries",
        sa.Column("state", sa.String(length=16), nullable=False, server_default="started"),
    )
    op.add_column(
        "missions",
        sa.Column("follows_deployment", sa.Boolean(), nullable=False, server_default=sa.false()),
    )


def downgrade() -> None:
    op.drop_column("missions", "follows_deployment")
    op.drop_column("webhook_deliveries", "state")
    op.drop_column("mission_delayed_runs", "queued_at")
    op.drop_column("mission_delayed_runs", "session_id")
