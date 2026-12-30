"""Indexes added to tables that already hold a lot, without blocking the turns that write them."""

from __future__ import annotations

from collections.abc import Mapping

from alembic import op
from sqlalchemy import text

from api.db.maintenance import TURN_MAINTENANCE_ON


def build_indexes_online(definitions: Mapping[str, str]) -> None:
    """Build each index (name to ``table (columns) WHERE ...``) beside the running application.

    PostgreSQL builds an index this way only outside a transaction: what the migrations did so far
    is committed first. So a migration calls this before its other changes, and a build that was
    cut off, which leaves an index nobody can use, is started again on the next run.
    """
    context = op.get_context()
    with context.autocommit_block():
        for name, definition in definitions.items():
            if not context.as_sql and op.get_bind().scalar(
                text(
                    "SELECT NOT indisvalid FROM pg_index WHERE indexrelid = to_regclass(:name)"
                ).bindparams(name=name)
            ):
                op.execute(f"DROP INDEX CONCURRENTLY {name}")
            op.execute(f"CREATE INDEX CONCURRENTLY IF NOT EXISTS {name} ON {definition}")
    # It lasted until the commit above, and the next migrations read every organization's rows.
    op.execute(TURN_MAINTENANCE_ON)


def drop_indexes_online(names: Mapping[str, str]) -> None:
    with op.get_context().autocommit_block():
        for name in names:
            op.execute(f"DROP INDEX CONCURRENTLY IF EXISTS {name}")
    op.execute(TURN_MAINTENANCE_ON)
