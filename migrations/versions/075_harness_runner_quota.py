"""What a member's own plan had left, as reported by the CLI on their runner.

``harness_runners.quota`` holds the latest report per harness (``{"claude_code": {...}}``),
each with its ``as_of`` time: a runner signs in with the member's own login, so there is no
stored subscription to keep it on.

Revision ID: 075_harness_runner_quota
Revises: 074_external_harnesses
Create Date: 2026-12-01 17:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision: str = "075_harness_runner_quota"
down_revision: str | None = "074_external_harnesses"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "harness_runners",
        sa.Column("quota", sa.JSON().with_variant(JSONB(), "postgresql"), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("harness_runners", "quota")
