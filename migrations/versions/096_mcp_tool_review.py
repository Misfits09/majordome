"""Remember what MCP tools said when accepted, and let a repository setup stay mandatory.

Revision ID: 096_mcp_tool_review
Revises: 094_recall_without_vectors
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "096_mcp_tool_review"
down_revision: str | None = "094_recall_without_vectors"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # Column defaults fill existing rows without an UPDATE, which forced row-level security
    # would hide from the schema owner.
    op.add_column(
        "mcp_servers",
        sa.Column("tool_review", postgresql.JSONB(), server_default="{}", nullable=False),
    )
    op.add_column(
        "repository_setups",
        sa.Column("blocks_on_failure", sa.Boolean(), server_default=sa.false(), nullable=False),
    )


def downgrade() -> None:
    op.drop_column("repository_setups", "blocks_on_failure")
    op.drop_column("mcp_servers", "tool_review")
