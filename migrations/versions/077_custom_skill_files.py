"""Supporting files of a skill written in the cockpit.

``custom_skill_files`` holds the files a person attached to a skill: a path relative to the
skill's folder, its UTF-8 text and whether it is executable. One row per file, so listing skills
never carries the contents. The skill is their parent: a delete takes them with it.

Revision ID: 077_custom_skill_files
Revises: 076_run_errors_and_health
Create Date: 2026-12-07 10:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "077_custom_skill_files"
down_revision: str | None = "076_run_errors_and_health"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "custom_skill_files"


def upgrade() -> None:
    op.create_table(
        _TABLE,
        sa.Column(
            "skill_id",
            sa.String(length=64),
            sa.ForeignKey("custom_skills.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("path", sa.String(length=1024), primary_key=True),
        sa.Column(
            "org_id",
            sa.String(length=64),
            sa.ForeignKey("organizations.id", ondelete="CASCADE"),
            nullable=False,
            index=True,
        ),
        sa.Column("content", sa.Text(), nullable=False),
        sa.Column("executable", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("updated_at", sa.BigInteger(), nullable=False),
    )
    if op.get_bind().dialect.name != "postgresql":
        return
    op.execute(f"ALTER TABLE {_TABLE} ENABLE ROW LEVEL SECURITY;")
    op.execute(f"ALTER TABLE {_TABLE} FORCE ROW LEVEL SECURITY;")
    op.execute(
        f"""
        CREATE POLICY tenant_isolation_{_TABLE} ON {_TABLE}
            FOR ALL
            USING (org_id = current_setting('app.current_org_id', true));
        """
    )


def downgrade() -> None:
    if op.get_bind().dialect.name == "postgresql":
        op.execute(f"DROP POLICY IF EXISTS tenant_isolation_{_TABLE} ON {_TABLE};")
    op.drop_table(_TABLE)
