"""Reading sessions and turns without going through all of them.

- Indexes for the jobs that run every few seconds and for the session list, built while the
  application goes on (``build_indexes_online``).
- ``turn_tool_calls``: the finished tool calls of a turn that still runs, a row each. They were
  added to a list on ``turn_traces``, which was written whole for each one. The list stays, and
  holds the calls of a turn that ended; traces written before read as they did.

Revision ID: 106_session_reads
Revises: 105_people_access
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from api.db.online_indexes import build_indexes_online, drop_indexes_online
from sqlalchemy.dialects import postgresql

revision: str = "106_session_reads"
down_revision: str | None = "105_people_access"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None
expand_only: bool = True

_CALLS = "turn_tool_calls"
_INDEXES = {
    "ix_turn_traces_running": "turn_traces (owner_instance) WHERE status = 'running'",
    "ix_turn_traces_cut_off": (
        "turn_traces (ended_at) WHERE status IN ('interrupted', 'cancelled')"
    ),
    "ix_sessions_org_updated": "sessions (org_id, updated_at DESC, id DESC)",
    "ix_sessions_processing": "sessions (updated_at) WHERE is_processing IS TRUE",
    "ix_sessions_with_workspace": "sessions (id) WHERE sandbox_status <> 'non_existent'",
}


def upgrade() -> None:
    build_indexes_online(_INDEXES)
    op.create_table(
        _CALLS,
        sa.Column("id", sa.BigInteger(), sa.Identity(), primary_key=True),
        sa.Column(
            "trace_id",
            sa.String(length=64),
            sa.ForeignKey("turn_traces.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "org_id",
            sa.String(length=64),
            sa.ForeignKey("organizations.id", ondelete="CASCADE"),
            nullable=False,
            index=True,
        ),
        sa.Column("call", postgresql.JSONB(), nullable=False),
    )
    op.create_index("ix_turn_tool_calls_trace", _CALLS, ["trace_id", "id"])
    op.execute(f"ALTER TABLE {_CALLS} ENABLE ROW LEVEL SECURITY")
    op.execute(f"ALTER TABLE {_CALLS} FORCE ROW LEVEL SECURITY")
    op.execute(
        f"CREATE POLICY tenant_isolation_{_CALLS} ON {_CALLS} FOR ALL "
        "USING (org_id = current_setting('app.current_org_id', true))"
    )


def downgrade() -> None:
    drop_indexes_online(_INDEXES)
    op.execute(
        f"""
        UPDATE turn_traces t SET tool_calls = t.tool_calls || kept.calls
          FROM (SELECT trace_id, jsonb_agg(call ORDER BY id) AS calls
                  FROM {_CALLS} GROUP BY trace_id) kept
         WHERE kept.trace_id = t.id
        """
    )
    op.drop_table(_CALLS)
