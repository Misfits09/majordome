"""Why a mission run failed, and whether a provider refused a harness credential.

``mission_runs`` gains ``error`` (what ended the run's turn, as a person reads it) and
``error_kind`` (the turn's ``TurnErrorKind``, so the cockpit offers the way out);
``provider_credentials`` gains ``health`` (``{"status": "rejected", "error", "at",
"alerted_at"}`` once the provider refused it, ``null`` while it works).

Revision ID: 076_run_errors_and_health
Revises: 075_harness_runner_quota
Create Date: 2026-12-03 10:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision: str = "076_run_errors_and_health"
down_revision: str | None = "075_harness_runner_quota"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("mission_runs", sa.Column("error", sa.Text(), nullable=True))
    op.add_column("mission_runs", sa.Column("error_kind", sa.String(length=32), nullable=True))
    op.add_column(
        "provider_credentials",
        sa.Column("health", sa.JSON().with_variant(JSONB(), "postgresql"), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("provider_credentials", "health")
    op.drop_column("mission_runs", "error_kind")
    op.drop_column("mission_runs", "error")
