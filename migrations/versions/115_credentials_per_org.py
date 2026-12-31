"""A member of several organizations links an account in each of them.

``user_credentials`` was unique per person and provider, whatever the organization. Row-level
security hides the other organization's row, so the second link failed on a row nobody saw.

Revision ID: 115_credentials_per_org
Revises: 113_retired_setting_keys
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "115_credentials_per_org"
down_revision: str | None = "113_retired_setting_keys"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

INDEX = "uq_user_credentials_provider"
TABLE = "user_credentials"


def upgrade() -> None:
    op.drop_index(INDEX, table_name=TABLE)
    op.create_index(INDEX, TABLE, ["org_id", "user_id", "provider"], unique=True)


def downgrade() -> None:
    op.drop_index(INDEX, table_name=TABLE)
    # The earlier index takes one row per person and provider: the latest link is kept.
    op.execute(f"ALTER TABLE {TABLE} NO FORCE ROW LEVEL SECURITY")
    op.execute(
        f"DELETE FROM {TABLE} older USING {TABLE} newer "
        "WHERE older.user_id = newer.user_id AND older.provider = newer.provider "
        "AND (older.updated_at, older.id) < (newer.updated_at, newer.id)"
    )
    op.execute(f"ALTER TABLE {TABLE} FORCE ROW LEVEL SECURITY")
    op.create_index(INDEX, TABLE, ["user_id", "provider"], unique=True)
