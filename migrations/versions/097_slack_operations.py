"""How each Slack bot is doing, and indexes for who a Slack user is and which threads are theirs.

Revision ID: 097_slack_operations
Revises: 094_recall_without_vectors
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "097_slack_operations"
down_revision: str | None = "094_recall_without_vectors"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("slack_bots", sa.Column("connection_status", postgresql.JSONB(), nullable=True))
    op.execute("CREATE INDEX ix_users_slack_user ON users ((settings ->> 'slack_user_id'))")
    op.execute("CREATE INDEX ix_users_email_lower ON users (lower(email))")
    # Only the sessions started in Slack: a small part of the table.
    op.execute(
        "CREATE INDEX ix_sessions_slack ON sessions "
        "(org_id, (metadata_json ->> 'slack_user_id'), updated_at) WHERE source = 'slack'"
    )


def downgrade() -> None:
    for index in ("ix_sessions_slack", "ix_users_email_lower", "ix_users_slack_user"):
        op.execute(f"DROP INDEX IF EXISTS {index}")
    op.drop_column("slack_bots", "connection_status")
