"""What a followed pull request was last told about, so that one result wakes its session once

Revision ID: 100_github_watch_progress
Revises: 098_mission_run_queue
Create Date: 2026-12-29 00:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "100_github_watch_progress"
down_revision: str | None = "098_mission_run_queue"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_COLUMNS = (("ci_reported", 96), ("head_seen", 64), ("conflict_reported", 64))


def upgrade() -> None:
    for name, length in _COLUMNS:
        op.add_column(
            "github_watches",
            sa.Column(name, sa.String(length), nullable=False, server_default=""),
        )


def downgrade() -> None:
    for name, _ in _COLUMNS:
        op.drop_column("github_watches", name)
