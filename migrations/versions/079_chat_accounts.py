"""Chat accounts: members' own Microsoft Teams, Mattermost and Discord users.

``chat_links`` records which person on a chat platform a member is, ``chat_link_codes`` the
one-time codes that prove it (only their hash), and ``chat_conversations`` the session a direct
chat continues, for the platforms whose direct chats have no threads.

Revision ID: 079_chat_accounts
Revises: 078_slack_access
Create Date: 2026-12-12 12:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "079_chat_accounts"
down_revision: str | None = "078_slack_access"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLES = ("chat_links", "chat_link_codes", "chat_conversations")


def _org() -> sa.Column[str]:
    return sa.Column(
        "org_id",
        sa.String(length=64),
        sa.ForeignKey("organizations.id", ondelete="CASCADE"),
        primary_key=True,
    )


def _member() -> sa.Column[str]:
    return sa.Column(
        "member_id",
        sa.String(length=64),
        sa.ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )


def upgrade() -> None:
    op.create_table(
        "chat_links",
        _org(),
        sa.Column("platform", sa.String(length=16), primary_key=True),
        sa.Column("chat_user_id", sa.String(length=128), primary_key=True),
        _member(),
        sa.Column("chat_user_name", sa.String(length=255), nullable=False, server_default=""),
        sa.Column("linked_at", sa.BigInteger(), nullable=False),
        sa.UniqueConstraint("org_id", "platform", "member_id", name="uq_chat_links_member"),
    )
    op.create_table(
        "chat_link_codes",
        _org(),
        sa.Column("code_hash", sa.String(length=64), primary_key=True),
        _member(),
        sa.Column("expires_at", sa.BigInteger(), nullable=False),
    )
    op.create_table(
        "chat_conversations",
        _org(),
        sa.Column("platform", sa.String(length=16), primary_key=True),
        sa.Column("conversation_id", sa.String(length=255), primary_key=True),
        sa.Column("session_id", sa.String(length=64), nullable=False),
        sa.Column("last_at", sa.BigInteger(), nullable=False),
    )
    if op.get_bind().dialect.name != "postgresql":
        return
    for table in _TABLES:
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY;")
        op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY;")
        op.execute(
            f"""
            CREATE POLICY tenant_isolation_{table} ON {table}
                FOR ALL
                USING (org_id = current_setting('app.current_org_id', true));
            """
        )


def downgrade() -> None:
    for table in reversed(_TABLES):
        if op.get_bind().dialect.name == "postgresql":
            op.execute(f"DROP POLICY IF EXISTS tenant_isolation_{table} ON {table};")
        op.drop_table(table)
