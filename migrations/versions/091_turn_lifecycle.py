"""One durable record of each turn accepted, started, stopped and taken over.

Revision ID: 091_turn_lifecycle
Revises: 090_session_message_turn
Create Date: 2026-12-26 21:00:00.000000

A message that starts a turn at once, and a turn the platform starts (a wait that ended, a resume),
used to live in the memory of one process until the turn began: ``session_queued_messages`` now
holds them too, with what their sender chose and the replica that is to run them. ``turn_traces``
says that a person stopped a turn, and which turn carried an interrupted one on.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "091_turn_lifecycle"
down_revision: str | None = "090_session_message_turn"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_QUEUED = "session_queued_messages"


def upgrade() -> None:
    op.add_column("turn_traces", sa.Column("stop_requested_at", sa.BigInteger(), nullable=True))
    op.add_column("turn_traces", sa.Column("continued_by", sa.String(length=64), nullable=True))
    op.add_column(_QUEUED, sa.Column("request", sa.JSON(), nullable=True))
    op.add_column(_QUEUED, sa.Column("owner_instance", sa.String(length=64), nullable=True))
    op.add_column(_QUEUED, sa.Column("owner_seen_at", sa.BigInteger(), nullable=True))
    op.add_column(_QUEUED, sa.Column("startable_at", sa.BigInteger(), nullable=True))
    op.add_column(_QUEUED, sa.Column("turn_id", sa.String(length=64), nullable=True))
    op.create_index("ix_session_queued_messages_turn_id", _QUEUED, ["turn_id"])


def downgrade() -> None:
    # An older version knows neither an accepted turn nor one the platform started: the first
    # waits like a message kept during a turn, which it starts, and the second is dropped.
    op.execute(f"UPDATE {_QUEUED} SET status = 'pending' WHERE status = 'accepted'")
    op.execute(
        f"UPDATE {_QUEUED} SET status = 'cancelled' WHERE delivery = 'turn' AND status = 'pending'"
    )
    op.execute("UPDATE turn_traces SET status = 'completed' WHERE status = 'cancelled'")
    op.drop_index("ix_session_queued_messages_turn_id", table_name=_QUEUED)
    for column in ("turn_id", "startable_at", "owner_seen_at", "owner_instance", "request"):
        op.drop_column(_QUEUED, column)
    op.drop_column("turn_traces", "continued_by")
    op.drop_column("turn_traces", "stop_requested_at")
