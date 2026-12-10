"""Slack read grants and bot choice, per agent.

``agent_personas.slack_channels`` holds the Slack channel ids an agent may read outside a Slack
thread (``[]``: nothing); ``slack_bot_id`` the bot that carries its Slack calls there (``""``:
the organization's global bot).

Revision ID: 078_slack_read_grants
Revises: 077_custom_skill_files
Create Date: 2026-12-10 10:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision: str = "078_slack_read_grants"
down_revision: str | None = "077_custom_skill_files"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "agent_personas",
        sa.Column(
            "slack_channels",
            sa.JSON().with_variant(JSONB(), "postgresql"),
            nullable=False,
            server_default=sa.text("'[]'"),
        ),
    )
    op.add_column(
        "agent_personas",
        sa.Column("slack_bot_id", sa.String(length=64), nullable=False, server_default=""),
    )


def downgrade() -> None:
    op.drop_column("agent_personas", "slack_bot_id")
    op.drop_column("agent_personas", "slack_channels")
