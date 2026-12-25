"""Where a mission's sandboxes may connect, and whose model endpoint may be internal.

Revision ID: 086_network_access
Revises: 085_org_memory_approval
Create Date: 2026-12-25 00:00:00.000000

``missions.network_access`` is empty (the organization's choice) or ``trusted``.
``provider_credentials.api_base_internal_allowed`` records that an organization administrator set
a team key's internal ``api_base``; an organization's own keys are trusted without it. Both take
their default, so no row is rewritten. The tables keep their forced row-level security.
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
    op.add_column(
        "provider_credentials",
        sa.Column(
            "api_base_internal_allowed", sa.Boolean(), nullable=False, server_default=sa.false()
        ),
    )


def downgrade() -> None:
    op.drop_column("provider_credentials", "api_base_internal_allowed")
    op.drop_column("missions", "network_access")
