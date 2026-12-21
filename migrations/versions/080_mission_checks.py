"""Missions that gate a pull request: a whole review every run, and pre-checks of their own.

Revision ID: 080_mission_checks
Revises: 079_chat_accounts
Create Date: 2026-12-21 12:00:00.000000

``full_review`` makes every run of a review mission review the whole pull request, not only the
commits since its last review. ``pre_checks`` holds the commands (``[{name, command}]``) the
platform runs in the run's sandbox on the pull request's head before the agent's first step.
The ``github_check`` delivery itself needs no change: deliveries are stored as JSON, and
``mission_deliveries.kind`` (20 characters) holds its name.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "080_mission_checks"
down_revision: str | None = "079_chat_accounts"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "missions"


def upgrade() -> None:
    op.add_column(
        _TABLE,
        sa.Column("full_review", sa.Boolean(), nullable=False, server_default=sa.false()),
    )
    op.add_column(
        _TABLE,
        sa.Column(
            "pre_checks",
            sa.JSON().with_variant(postgresql.JSONB(), "postgresql"),
            nullable=False,
            server_default=sa.text("'[]'"),
        ),
    )


def downgrade() -> None:
    op.drop_column(_TABLE, "pre_checks")
    op.drop_column(_TABLE, "full_review")
