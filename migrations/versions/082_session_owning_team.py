"""A team mission's sessions name the team that owns them, which its administrators administer.

Revision ID: 082_session_owning_team
Revises: 081_mission_run_results
Create Date: 2026-12-24 15:00:00.000000

``shared_teams`` says who may open a session, and its owner may change it; ``mission_team`` is
written by the platform when a team's mission runs. The sessions of earlier runs are given theirs.
"""

from collections.abc import Sequence

from alembic import op

revision: str = "082_session_owning_team"
down_revision: str | None = "081_mission_run_results"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    if op.get_bind().dialect.name != "postgresql":
        return
    op.execute(
        """
        UPDATE sessions AS s
           SET metadata_json =
               (s.metadata_json::jsonb || jsonb_build_object('mission_team', m.team_id))::json
          FROM missions AS m
         WHERE s.metadata_json::jsonb ->> 'mission_id' = m.id
           AND s.org_id = m.org_id
           AND m.scope = 'team'
        """
    )


def downgrade() -> None:
    if op.get_bind().dialect.name != "postgresql":
        return
    op.execute(
        "UPDATE sessions SET metadata_json = (metadata_json::jsonb - 'mission_team')::json "
        "WHERE metadata_json::jsonb ? 'mission_team'"
    )
