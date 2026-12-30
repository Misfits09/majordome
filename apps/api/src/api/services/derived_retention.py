"""Deleting derived rows that nothing reads any more: embeddings of code nobody searches, counters
of spend windows that are over, event counters of sessions that no longer exist.

In small batches, each its own transaction, so that no turn waits for a sweep.
"""

from __future__ import annotations

import logging
from typing import Any

from sqlalchemy import text

from api.db.maintenance import maintenance_problem
from api.db.session import DatabaseSessionManager

logger = logging.getLogger(__name__)

BATCH = 1_000
# A window ends after 31 days at most, and a turn's or a session's counter is touched by each of
# its calls: past this, none is read again.
COUNTER_IDLE_SECONDS = 62 * 86_400
_ORPHAN_IDLE_SECONDS = 30 * 86_400

# The outer condition again: the row may have been used since the batch was chosen.
_UNUSED_EMBEDDINGS = text(
    """
    DELETE FROM code_embeddings WHERE last_used_at < :before AND id IN (
        SELECT id FROM code_embeddings
         WHERE org_id = :org AND created_at < :before AND last_used_at < :before LIMIT :batch)
    """
)
_CLOSED_COUNTERS = text(
    """
    DELETE FROM spend_counters
     WHERE org_id = :org AND updated_at < :before AND ctid = ANY(ARRAY(
        SELECT c.ctid FROM spend_counters c
         WHERE c.org_id = :org AND c.updated_at < :before
           AND (c.window_start > 0 OR c.subject_key LIKE '%|turn:%'
                OR (c.subject_key LIKE '%|session:%' AND NOT EXISTS (
                    SELECT 1 FROM sessions s
                     WHERE s.id = substring(c.subject_key FROM '\\|session:(.*)$'))))
         LIMIT :batch))
    """
)
_ORPHAN_EVENT_COUNTERS = text(
    """
    DELETE FROM session_event_counters WHERE updated_at < :before AND session_id IN (
        SELECT c.session_id FROM session_event_counters c
         WHERE c.updated_at < :before
           AND NOT EXISTS (SELECT 1 FROM sessions s WHERE s.id = c.session_id)
         LIMIT :batch)
    """
)


async def _in_batches(
    manager: DatabaseSessionManager, statement: Any, org_id: str | None, **values: Any
) -> int:
    total = 0
    while True:
        async with manager.session(tenant_org_id=org_id) as session:
            result = await session.execute(statement, {**values, "batch": BATCH})
            deleted = int(getattr(result, "rowcount", 0) or 0)
        total += deleted
        if deleted < BATCH:
            return total


async def delete_unused_embeddings(
    manager: DatabaseSessionManager, org_id: str, before: int
) -> int:
    return await _in_batches(manager, _UNUSED_EMBEDDINGS, org_id, org=org_id, before=before)


async def delete_closed_counters(manager: DatabaseSessionManager, org_id: str, now: int) -> int:
    before = now - COUNTER_IDLE_SECONDS
    return await _in_batches(manager, _CLOSED_COUNTERS, org_id, org=org_id, before=before)


async def delete_orphan_event_counters(manager: DatabaseSessionManager, now: int) -> int:
    """The counters name no organization, so only a connection that sees the sessions of all of
    them can tell which are orphans."""
    async with manager.session() as session:
        if problem := await maintenance_problem(session):
            logger.warning("Event counters are left alone: %s", problem)
            return 0
    return await _in_batches(
        manager, _ORPHAN_EVENT_COUNTERS, None, before=now - _ORPHAN_IDLE_SECONDS
    )
