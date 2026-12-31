"""What waits for a person, who has the cockpit open, and what became of pull requests.

- ``open_pages``: when a page of the person was last connected, to any server.
- ``input_requests``: the approvals and questions that wait for a person, and the direct message
  that carries each one to them while they are away. A row lives as long as its request; it has no
  foreign key to the session, whose deletion must still close the message.
- ``opened_pull_requests``: each pull request the agent opened, and how it ended. Not tied to its
  session, mission, agent or team, which may be deleted before the results are read.
- ``organizations.results_since``: from when those are recorded. The rows that exist get the time
  of the upgrade: what happened before it is unknown, not zero.

Forced row-level security on each.

Revision ID: 118_input_requests_and_results
Revises: 117_identity_provider_groups
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "118_input_requests_and_results"
down_revision: str | None = "117_identity_provider_groups"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None
expand_only: bool = True

_TABLES = ("open_pages", "input_requests", "opened_pull_requests")


def _org(*, primary_key: bool = False) -> sa.Column[str]:
    return sa.Column(
        "org_id",
        sa.String(length=64),
        sa.ForeignKey("organizations.id", ondelete="CASCADE"),
        nullable=False,
        primary_key=primary_key,
    )


def _text(name: str, length: int, *, nullable: bool = False) -> sa.Column[str]:
    if nullable:
        return sa.Column(name, sa.String(length=length), nullable=True)
    return sa.Column(name, sa.String(length=length), nullable=False, server_default="")


def _when(name: str, *, nullable: bool = False) -> sa.Column[int]:
    return sa.Column(name, sa.BigInteger(), nullable=nullable)


def _create_open_pages() -> None:
    op.create_table(
        "open_pages",
        _org(primary_key=True),
        sa.Column("user_id", sa.String(length=64), primary_key=True),
        _when("seen_at"),
    )
    op.create_index("ix_open_pages_seen_at", "open_pages", ["seen_at"])


def _create_input_requests() -> None:
    op.create_table(
        "input_requests",
        _org(primary_key=True),
        sa.Column("session_id", sa.String(length=64), primary_key=True),
        sa.Column("gate_id", sa.String(length=255), primary_key=True),
        sa.Column("user_id", sa.String(length=64), nullable=False),
        _text("title", 300),
        sa.Column("state", sa.String(length=16), nullable=False, server_default="waiting"),
        _text("outcome", 16),
        _when("opened_at"),
        _when("tried_at", nullable=True),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default="0"),
        _text("channel", 64),
        _text("message_ts", 64),
    )
    op.create_index("ix_input_requests_state", "input_requests", ["state", "opened_at"])


def _create_opened_pull_requests() -> None:
    op.create_table(
        "opened_pull_requests",
        sa.Column("id", sa.String(length=64), primary_key=True),
        _org(),
        sa.Column("forge", sa.String(length=16), nullable=False),
        sa.Column("repository", sa.String(length=255), nullable=False),
        sa.Column("number", sa.Integer(), nullable=False),
        sa.Column("url", sa.Text(), nullable=False),
        sa.Column("session_id", sa.String(length=64), nullable=False, index=True),
        _text("mission_id", 64, nullable=True),
        _text("agent_id", 64, nullable=True),
        _text("team_id", 64, nullable=True),
        sa.Column("state", sa.String(length=16), nullable=False, server_default="open"),
        _when("opened_at"),
        _when("closed_at", nullable=True),
        sa.UniqueConstraint(
            "org_id", "forge", "repository", "number", name="uq_opened_pull_requests"
        ),
    )
    op.create_index(
        "ix_opened_pull_requests_opened", "opened_pull_requests", ["org_id", "opened_at"]
    )


def upgrade() -> None:
    _create_open_pages()
    _create_input_requests()
    _create_opened_pull_requests()
    op.add_column(
        "organizations",
        sa.Column(
            "results_since",
            sa.BigInteger(),
            nullable=False,
            server_default=sa.text("floor(extract(epoch from now()))::bigint"),
        ),
    )
    for table in _TABLES:
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
        op.execute(
            f"CREATE POLICY tenant_isolation_{table} ON {table} FOR ALL "
            "USING (org_id = current_setting('app.current_org_id', true))"
        )


def downgrade() -> None:
    op.drop_column("organizations", "results_since")
    for table in reversed(_TABLES):
        op.drop_table(table)
