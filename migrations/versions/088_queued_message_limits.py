"""What the sender of a held message may do is stored with it.

Revision ID: 088_queued_message_limits
Revises: 087_endpoint_and_webhook_keys
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "088_queued_message_limits"
down_revision: str | None = "087_endpoint_and_webhook_keys"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("session_queued_messages", sa.Column("limits", sa.JSON(), nullable=True))


def downgrade() -> None:
    op.drop_column("session_queued_messages", "limits")
