"""Who named a model credential's endpoint, and each organization's webhook secret.

A member's or a team's own endpoint is called only at public addresses; an internal one is for
an organization administrator to name. Rows written before ``api_base_set_by`` stay ``NULL``,
which is trusted for the organization's keys only, so no row is rewritten (and a schema owner
that row-level security binds can run this).

``webhook_secrets`` holds one sealed secret per organization, under forced row-level security.

Revision ID: 087_endpoint_and_webhook_keys
Revises: 086_network_access
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "087_endpoint_and_webhook_keys"
down_revision = "086_network_access"
branch_labels = None
depends_on = None

_TABLE = "webhook_secrets"


def upgrade() -> None:
    op.add_column("provider_credentials", sa.Column("api_base_set_by", sa.String(8), nullable=True))
    op.create_table(
        _TABLE,
        sa.Column(
            "org_id",
            sa.String(length=64),
            sa.ForeignKey("organizations.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("encrypted_secret", sa.Text(), nullable=False),
        sa.Column("fingerprint", sa.String(length=50), nullable=False),
        sa.Column("created_at", sa.BigInteger(), nullable=False),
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
    op.drop_column("provider_credentials", "api_base_set_by")
