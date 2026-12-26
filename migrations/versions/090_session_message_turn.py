"""Say on each message of the model's log which turn of the conversation it was logged for.

Revision ID: 090_session_message_turn
Revises: 089_chat_thread_participants
Create Date: 2026-12-26 10:00:00.000000

A rewind and a fork cut the log at a turn. The log holds more or fewer turns than the
conversation (a refused one leaves nothing, a repeated one leaves two), so counting its messages
finds another turn. Older rows keep no number and are counted as before.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "090_session_message_turn"
down_revision: str | None = "089_chat_thread_participants"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("session_messages", sa.Column("turn", sa.Integer(), nullable=True))


def downgrade() -> None:
    op.drop_column("session_messages", "turn")
