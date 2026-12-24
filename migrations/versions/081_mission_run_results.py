"""A mission run's result, kept for its caller, and the member who asked for it.

Revision ID: 081_mission_run_results
Revises: 080_mission_checks
Create Date: 2026-12-24 12:00:00.000000

``mission_runs.result`` holds what a ``caller`` delivery hands back (read through the API).
``caller_user_id`` is the member who started the run (Run now, or a webhook members call): they may
read and cancel it. ``item.actor`` cannot say so: a forge login may read like a member's id.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "081_mission_run_results"
down_revision: str | None = "080_mission_checks"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "mission_runs"


def upgrade() -> None:
    op.add_column(
        _TABLE,
        sa.Column("result", sa.JSON().with_variant(postgresql.JSONB(), "postgresql")),
    )
    op.add_column(
        _TABLE,
        sa.Column("caller_user_id", sa.String(length=64), nullable=False, server_default=""),
    )


def downgrade() -> None:
    op.drop_column(_TABLE, "caller_user_id")
    op.drop_column(_TABLE, "result")
