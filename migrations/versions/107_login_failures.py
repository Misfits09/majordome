"""Failed password sign-ins counted per account and address.

``users.login_failures`` holds, for each address that has failed, how many times and until when
that address is locked out of that account. The account-wide count stays where it was, as a
higher backstop against guessing spread over many addresses. Accounts locked before the upgrade
stay locked until their lock ends.

Revision ID: 107_login_failures
Revises: 106_session_reads
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "107_login_failures"
down_revision: str | None = "106_session_reads"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None
expand_only: bool = True


def upgrade() -> None:
    op.add_column(
        "users",
        sa.Column(
            "login_failures",
            postgresql.JSONB(),
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
    )


def downgrade() -> None:
    op.drop_column("users", "login_failures")
