"""Slack access: members' own Slack connections and missions bound to a channel.

``slack_bots`` gains the Slack app's OAuth client (the secret sealed), which members connect
their Slack accounts through; ``missions.slack_bindings`` holds the channels a mission was bound to
from Slack. Connecting replaces pairing, so ``slack_pairing_codes`` goes.

Revision ID: 078_slack_access
Revises: 077_custom_skill_files
Create Date: 2026-12-11 12:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision: str = "078_slack_access"
down_revision: str | None = "077_custom_skill_files"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("slack_bots", sa.Column("oauth_client_id", sa.String(length=64), nullable=True))
    op.add_column(
        "slack_bots", sa.Column("oauth_client_secret_encrypted", sa.Text(), nullable=True)
    )
    op.add_column(
        "slack_bots",
        sa.Column("oauth_client_secret_fingerprint", sa.String(length=64), nullable=True),
    )
    op.add_column(
        "missions",
        sa.Column(
            "slack_bindings",
            sa.JSON().with_variant(JSONB(), "postgresql"),
            nullable=False,
            server_default="[]",
        ),
    )
    op.drop_table("slack_pairing_codes")


def downgrade() -> None:
    op.create_table(
        "slack_pairing_codes",
        sa.Column("code_hash", sa.String(length=64), primary_key=True),
        sa.Column("slack_user_id", sa.String(length=64), nullable=False),
        sa.Column("team_id", sa.String(length=64), nullable=False),
        sa.Column("expires_at", sa.BigInteger(), nullable=False),
    )
    op.create_index(
        "ix_slack_pairing_codes_slack_user_id", "slack_pairing_codes", ["slack_user_id"]
    )
    op.create_index("ix_slack_pairing_codes_expires_at", "slack_pairing_codes", ["expires_at"])
    op.drop_column("missions", "slack_bindings")
    op.drop_column("slack_bots", "oauth_client_secret_fingerprint")
    op.drop_column("slack_bots", "oauth_client_secret_encrypted")
    op.drop_column("slack_bots", "oauth_client_id")
