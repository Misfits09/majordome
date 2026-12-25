"""Where a mission's sandboxes may connect.

Revision ID: 086_network_access
Revises: 085_org_memory_approval
Create Date: 2026-12-25 00:00:00.000000

``missions.network_access`` is empty (the organization's choice) or ``trusted``. It takes its
default, so no row is rewritten. The table keeps its forced row-level security.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "086_network_access"
down_revision: str | None = "085_org_memory_approval"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "missions",
        sa.Column("network_access", sa.String(16), nullable=False, server_default=""),
    )


def downgrade() -> None:
    op.drop_column("missions", "network_access")
