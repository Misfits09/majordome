"""Linked members keep the chat threads they took part in.

A Teams, Mattermost or Discord thread's session belongs to a guest and was open to the organization
from its link, so nobody noted who took part. Now that only participants open a private channel's,
the members whose own messages the session holds become its collaborators: written in the thread
(as every platform's messages start), by someone still linked on that platform.

Revision ID: 089_chat_thread_participants
Revises: 088_queued_message_limits
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "089_chat_thread_participants"
down_revision: str | None = "088_queued_message_limits"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_ADD_PARTICIPANTS = """
UPDATE sessions AS s
SET metadata_json = jsonb_set(
    s.metadata_json,
    '{collaborators}',
    CASE WHEN jsonb_typeof(s.metadata_json -> 'collaborators') = 'array'
         THEN s.metadata_json -> 'collaborators' ELSE '[]'::jsonb END || took_part.members
)
FROM (
    SELECT t.id, jsonb_agg(DISTINCT l.member_id) AS members
    FROM sessions AS t
    CROSS JOIN LATERAL jsonb_array_elements(
        CASE WHEN jsonb_typeof(t.conversation_history) = 'array'
             THEN t.conversation_history ELSE '[]'::jsonb END
    ) AS m
    JOIN chat_links AS l
      ON l.org_id = t.org_id
     AND l.platform = t.metadata_json ->> 'chat_platform'
     AND l.member_id = m ->> 'author_user_id'
    WHERE t.source = 'chat'
      AND t.metadata_json ->> 'chat_direct' = 'false'
      AND NOT t.metadata_json ? 'forked_from'
      AND m ->> 'role' = 'user'
      AND starts_with(m ->> 'content', '[Speaker: ')
      AND l.member_id <> t.user_id
      AND NOT COALESCE(t.metadata_json -> 'collaborators', '[]'::jsonb) ? l.member_id
    GROUP BY t.id
) AS took_part
WHERE s.id = took_part.id
"""


def upgrade() -> None:
    # Another dialect runs these migrations in tests only, on an empty database.
    if op.get_bind().dialect.name == "postgresql":
        op.execute(_ADD_PARTICIPANTS)


def downgrade() -> None:
    """Nothing: who takes part is no one's to forget, and older releases read it the same way."""
