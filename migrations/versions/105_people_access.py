"""How a person's access ends: a version of their sign-ins, and who left an organization.

- ``users.session_version``: carried by every session token. Raising it ends the sign-ins made
  before; a token issued before this migration carries none, which reads as 0.
- ``former_members``: who was removed from an organization, by whom and when. Without it, a
  person's next single sign-on would make them a member again. Forced row-level security.

Revision ID: 105_people_access
Revises: 103_skill_sources
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "105_people_access"
down_revision: str | None = "103_skill_sources"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "former_members"


def upgrade() -> None:
    op.add_column(
        "users",
        sa.Column("session_version", sa.Integer(), nullable=False, server_default="0"),
    )
    op.create_table(
        _TABLE,
        sa.Column(
            "org_id",
            sa.String(length=64),
            sa.ForeignKey("organizations.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column(
            "user_id",
            sa.String(length=64),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("role", sa.String(length=50), nullable=False),
        sa.Column("removed_by", sa.String(length=64), nullable=False),
        sa.Column("removed_at", sa.BigInteger(), nullable=False),
    )
    if op.get_bind().dialect.name != "postgresql":
        return
    op.execute(f"ALTER TABLE {_TABLE} ENABLE ROW LEVEL SECURITY")
    op.execute(f"ALTER TABLE {_TABLE} FORCE ROW LEVEL SECURITY")
    op.execute(
        f"CREATE POLICY tenant_isolation_{_TABLE} ON {_TABLE} FOR ALL "
        "USING (org_id = current_setting('app.current_org_id', true))"
    )


def downgrade() -> None:
    op.drop_table(_TABLE)
    op.drop_column("users", "session_version")
