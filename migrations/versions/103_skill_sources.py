"""Pinned and renamed sources, skill versions, one skill per name and owner.

- ``external_sources.repository_id``: the forge's permanent id, so a renamed repository is
  followed and another one taking its old name is not.
- ``external_source_links.deactivated_by_sync``: only a skill the synchronisation switched off
  is switched back on. Links already ``missing`` were switched off by it.
- ``custom_skill_versions``: what a skill held before a change (forced row-level security).
- Every source's catalogue is built again once, and a link that left files out is applied again:
  a passing failure was stored before as if it were the content.
- A unique index on a skill's owner and name. Duplicates made before it are renamed, never
  deleted: the one following a source, else the latest saved, keeps the name, and the others
  get their id's end appended.

The data changes lift ``FORCE ROW LEVEL SECURITY`` for their own statements: the schema owner
has no tenant and, without ``BYPASSRLS``, would see no row.

Revision ID: 103_skill_sources
Revises: 100_github_watch_progress
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "103_skill_sources"
down_revision: str | None = "100_github_watch_progress"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_VERSIONS = "custom_skill_versions"
_INDEX = "uq_custom_skills_owner_name"
_FORCED = ("custom_skills", "external_source_links", "external_sources")

# The keeper of each name sorts first; the others are renamed within the column's 100 characters.
_RENAME_DUPLICATES = """
WITH ranked AS (
    SELECT s.id, row_number() OVER (
        PARTITION BY s.org_id, s.scope, coalesce(s.user_id, ''), coalesce(s.team_id, ''), s.name
        ORDER BY (l.id IS NULL), s.updated_at DESC, s.id
    ) AS place
    FROM custom_skills s
    LEFT JOIN external_source_links l
        ON l.org_id = s.org_id AND l.kind = 'skill' AND l.object_id = s.id
)
UPDATE custom_skills SET name = left(custom_skills.name, 80) || '-' || right(custom_skills.id, 12)
FROM ranked WHERE ranked.id = custom_skills.id AND ranked.place > 1
"""


def _without_forced_security(statements: list[str]) -> None:
    for table in _FORCED:
        op.execute(f"ALTER TABLE {table} NO FORCE ROW LEVEL SECURITY")
    for statement in statements:
        op.execute(statement)
    for table in _FORCED:
        op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")


def upgrade() -> None:
    op.add_column(
        "external_sources",
        sa.Column("repository_id", sa.String(length=32), nullable=False, server_default=""),
    )
    op.add_column(
        "external_source_links",
        sa.Column("deactivated_by_sync", sa.Boolean(), nullable=False, server_default=sa.false()),
    )
    op.create_table(
        _VERSIONS,
        sa.Column("id", sa.String(length=64), primary_key=True),
        sa.Column(
            "org_id",
            sa.String(length=64),
            sa.ForeignKey("organizations.id", ondelete="CASCADE"),
            nullable=False,
            index=True,
        ),
        sa.Column(
            "skill_id",
            sa.String(length=64),
            sa.ForeignKey("custom_skills.id", ondelete="CASCADE"),
            nullable=False,
            index=True,
        ),
        sa.Column("position", sa.BigInteger(), nullable=False),
        sa.Column("name", sa.String(length=100), nullable=False),
        sa.Column("description", sa.Text(), nullable=False),
        sa.Column("body", sa.Text(), nullable=False),
        sa.Column(
            "files",
            sa.JSON().with_variant(postgresql.JSONB(), "postgresql"),
            nullable=False,
        ),
        sa.Column("commit", sa.String(length=64), nullable=False),
        sa.Column("cause", sa.String(length=16), nullable=False),
        sa.Column("created_at", sa.BigInteger(), nullable=False),
    )
    if op.get_bind().dialect.name != "postgresql":
        return
    op.execute(f"ALTER TABLE {_VERSIONS} ENABLE ROW LEVEL SECURITY")
    op.execute(f"ALTER TABLE {_VERSIONS} FORCE ROW LEVEL SECURITY")
    op.execute(
        f"CREATE POLICY tenant_isolation_{_VERSIONS} ON {_VERSIONS} FOR ALL "
        "USING (org_id = current_setting('app.current_org_id', true))"
    )
    _without_forced_security(
        [
            "UPDATE external_source_links SET deactivated_by_sync = true WHERE status = 'missing'",
            _RENAME_DUPLICATES,
            "UPDATE external_sources SET catalogue = jsonb_set(catalogue::jsonb, '{commit}', "
            "'\"\"') WHERE jsonb_typeof(catalogue::jsonb) = 'object'",
            "UPDATE external_source_links SET commit = '', digest = '' "
            "WHERE problem LIKE 'Not carried:%'",
        ]
    )
    op.execute(
        f"CREATE UNIQUE INDEX {_INDEX} ON custom_skills "
        "(org_id, scope, coalesce(user_id, ''), coalesce(team_id, ''), name)"
    )


def downgrade() -> None:
    if op.get_bind().dialect.name == "postgresql":
        op.execute(f"DROP INDEX IF EXISTS {_INDEX}")
        op.execute(f"DROP POLICY IF EXISTS tenant_isolation_{_VERSIONS} ON {_VERSIONS}")
    op.drop_table(_VERSIONS)
    op.drop_column("external_source_links", "deactivated_by_sync")
    op.drop_column("external_sources", "repository_id")
