"""Mark estimated ledger entries, and let a subagent role leave its temperature unset.

Revision ID: 093_model_call_estimates
Revises: 092_relayed_decisions
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "093_model_call_estimates"
down_revision: str | None = "092_relayed_decisions"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "usage_events",
        sa.Column("estimated", sa.Boolean(), nullable=False, server_default=sa.false()),
    )
    op.alter_column("subagent_configs", "temperature", existing_type=sa.Float(), nullable=True)


def downgrade() -> None:
    # Row-level security is forced on the owner too: lifted to reach every organization's rows.
    op.execute("ALTER TABLE subagent_configs NO FORCE ROW LEVEL SECURITY")
    op.execute("UPDATE subagent_configs SET temperature = 0.2 WHERE temperature IS NULL")
    op.execute("ALTER TABLE subagent_configs FORCE ROW LEVEL SECURITY")
    op.alter_column("subagent_configs", "temperature", existing_type=sa.Float(), nullable=False)
    op.drop_column("usage_events", "estimated")
