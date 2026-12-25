"""Organization memories an agent writes wait for an administrator's approval.

Revision ID: 085_org_memory_approval
Revises: 084_live_mission_runs
Create Date: 2026-12-25 00:00:00.000000

``memories.status`` is ``pending`` until approved; ``replaces_id`` names the memory a pending one
would take the place of, whose text ``replaced_content`` keeps once approved. Memories already
stored stay ``active``. The table keeps its forced row-level security.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "085_org_memory_approval"
down_revision: str | None = "084_live_mission_runs"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "memories",
        sa.Column("status", sa.String(16), nullable=False, server_default="active"),
    )
    op.add_column("memories", sa.Column("replaces_id", sa.String(64), nullable=True))
    op.add_column("memories", sa.Column("replaced_content", sa.Text(), nullable=True))


def downgrade() -> None:
    # A proposal nobody approved must not become a memory by losing its status.
    op.execute("DELETE FROM memories WHERE status <> 'active'")
    for column in ("replaced_content", "replaces_id", "status"):
        op.drop_column("memories", column)
