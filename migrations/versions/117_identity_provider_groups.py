"""Groups and people of the identity provider.

- ``group_mappings``: what a group gives, a role in the organization or a place in a team.
- ``identity_members``: whose role and teams follow their groups. Nobody's do after the upgrade.
- ``team_memberships.from_groups``: a place in a team that a group gave, and its loss takes back.
- ``scim_tokens``, ``scim_users``, ``scim_groups``, ``scim_group_members``: what the provider
  provisions. A person is only linked to an account once a sign-in proves the address, or when the
  account is already a member's.

Forced row-level security on each.

Revision ID: 117_identity_provider_groups
Revises: 115_credentials_per_org
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "117_identity_provider_groups"
down_revision: str | None = "115_credentials_per_org"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None
expand_only: bool = True

_TABLES = (
    "group_mappings",
    "identity_members",
    "scim_tokens",
    "scim_users",
    "scim_groups",
    "scim_group_members",
)


def _id() -> sa.Column[str]:
    return sa.Column("id", sa.String(length=64), primary_key=True)


def _org(*, primary_key: bool = False) -> sa.Column[str]:
    return sa.Column(
        "org_id",
        sa.String(length=64),
        sa.ForeignKey("organizations.id", ondelete="CASCADE"),
        nullable=False,
        primary_key=primary_key,
        index=not primary_key,
    )


def _json(name: str, empty: str) -> sa.Column[object]:
    return sa.Column(name, postgresql.JSONB(), nullable=False, server_default=sa.text(empty))


def _when(name: str, *, nullable: bool = False) -> sa.Column[int]:
    return sa.Column(name, sa.BigInteger(), nullable=nullable)


def _create_mappings() -> None:
    op.create_table(
        "group_mappings",
        _id(),
        _org(),
        sa.Column("group_name", sa.String(length=255), nullable=False),
        sa.Column("role", sa.String(length=50), nullable=True),
        sa.Column(
            "team_id",
            sa.String(length=64),
            sa.ForeignKey("teams.id", ondelete="CASCADE"),
            nullable=True,
            index=True,
        ),
        sa.Column("team_role", sa.String(length=16), nullable=True),
        sa.Column("created_by", sa.String(length=64), nullable=False),
        _when("created_at"),
        sa.CheckConstraint("(role IS NULL) <> (team_id IS NULL)", name="ck_group_mappings_target"),
    )
    op.create_index(
        "uq_group_mappings_role",
        "group_mappings",
        ["org_id", "group_name"],
        unique=True,
        postgresql_where=sa.text("role IS NOT NULL"),
    )
    op.create_index(
        "uq_group_mappings_team",
        "group_mappings",
        ["org_id", "group_name", "team_id"],
        unique=True,
        postgresql_where=sa.text("team_id IS NOT NULL"),
    )


def _create_members() -> None:
    op.create_table(
        "identity_members",
        _org(primary_key=True),
        sa.Column(
            "user_id",
            sa.String(length=64),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("by_groups", sa.Boolean(), nullable=False, server_default=sa.false()),
        _json("claim_groups", "'[]'"),
        _json("kept_teams", "'{}'"),
    )
    op.add_column(
        "team_memberships",
        sa.Column("from_groups", sa.Boolean(), nullable=False, server_default=sa.false()),
    )


def _create_scim() -> None:
    op.create_table(
        "scim_tokens",
        _id(),
        _org(),
        sa.Column("name", sa.String(length=100), nullable=False),
        sa.Column("secret_hash", sa.String(length=64), nullable=False),
        sa.Column("created_by", sa.String(length=64), nullable=False),
        _when("created_at"),
        _when("last_used_at", nullable=True),
    )
    op.create_table(
        "scim_users",
        _id(),
        _org(),
        sa.Column(
            "user_id",
            sa.String(length=64),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
            index=True,
        ),
        sa.Column("user_name", sa.String(length=255), nullable=False),
        sa.Column("external_id", sa.String(length=255), nullable=True),
        sa.Column("email", sa.String(length=255), nullable=False, server_default=""),
        sa.Column("display_name", sa.String(length=255), nullable=False, server_default=""),
        sa.Column("given_name", sa.String(length=255), nullable=False, server_default=""),
        sa.Column("family_name", sa.String(length=255), nullable=False, server_default=""),
        sa.Column("active", sa.Boolean(), nullable=False),
        _when("created_at"),
        _when("updated_at"),
    )
    op.create_table(
        "scim_groups",
        _id(),
        _org(),
        sa.Column("display_name", sa.String(length=255), nullable=False),
        sa.Column("external_id", sa.String(length=255), nullable=True),
        _when("created_at"),
        _when("updated_at"),
    )
    op.create_table(
        "scim_group_members",
        sa.Column(
            "group_id",
            sa.String(length=64),
            sa.ForeignKey("scim_groups.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column(
            "scim_user_id",
            sa.String(length=64),
            sa.ForeignKey("scim_users.id", ondelete="CASCADE"),
            primary_key=True,
            index=True,
        ),
        _org(),
    )
    for table, column in (("scim_users", "user_name"), ("scim_groups", "display_name")):
        op.create_index(
            f"uq_{table}_name", table, ["org_id", sa.text(f"lower({column})")], unique=True
        )
        op.create_index(f"ix_{table}_external", table, ["org_id", "external_id"])
    op.create_index("ix_scim_users_email", "scim_users", ["org_id", sa.text("lower(email)")])


def upgrade() -> None:
    _create_mappings()
    _create_members()
    _create_scim()
    for table in _TABLES:
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
        op.execute(
            f"CREATE POLICY tenant_isolation_{table} ON {table} FOR ALL "
            "USING (org_id = current_setting('app.current_org_id', true))"
        )


def downgrade() -> None:
    op.drop_column("team_memberships", "from_groups")
    for table in reversed(_TABLES):
        op.drop_table(table)
