"""Letting the schema owner work across organizations under forced row-level security.

Migrations and the cross-tenant jobs run as the schema owner. A superuser, or a role with
``BYPASSRLS``, sees every row whatever the policies say. The administrator role of most managed
databases is neither, and ``FORCE ROW LEVEL SECURITY`` binds the owner like anyone else: its
queries silently return nothing. For such an owner every protected table gets one more policy,
which names that role and applies only while ``app.maintenance`` is ``on``. The application role
is not named by it, and an installation that uses one role for both stays isolated because only
migrations and maintenance connections turn the setting on. There the application's queries meet
this policy too, so once the migrations are done it is written in a form an index can serve.
"""

from __future__ import annotations

import logging
import os
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

from sqlalchemy import event, text
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import AsyncSession

from api.db.models import Base

logger = logging.getLogger(__name__)

MAINTENANCE_POLICY = "schema_owner_maintenance"
_MAINTENANCE_IS_ON = "current_setting('app.maintenance', true) = 'on'"
# PostgreSQL ORs this with the tenant policy, and an arm that no index serves makes every query of
# a role both policies name read all organizations. A comparison with a value that is NULL while
# the setting is off finds nothing through the org_id index, and every organization when it is on.
_EVERY_ORG_THROUGH_THE_INDEX = f"org_id >= CASE WHEN {_MAINTENANCE_IS_ON} THEN '' END"
TURN_MAINTENANCE_ON = text("SELECT set_config('app.maintenance', 'on', true)")
_FOR_THE_CONNECTION = "SELECT set_config('app.maintenance', '{}', false)"
ALLOW_LIMITED_ENV = "MAJORDOME_ALLOW_LIMITED_MAINTENANCE"

# Protected tables that later revisions dropped or renamed: an upgrade from before them reads them.
_RETIRED_TABLES = ("byok_credentials", "policies", "scheduled_missions", "triggers")

# Which of Majordome's tables (a database may hold others, left alone) have rows the current role
# cannot see across organizations, and whether it may change that. ``row_security_active`` is false
# for a superuser and for BYPASSRLS.
_HIDDEN_TABLES = text(
    f"""
    SELECT quote_ident(c.relname), pg_has_role(current_user, c.relowner, 'USAGE')
      FROM pg_class c
     WHERE c.relnamespace = 'public'::regnamespace
       AND c.relname::text = ANY(:tables)
       AND c.relkind IN ('r', 'p')
       AND c.relrowsecurity
       AND row_security_active(c.oid)
       AND NOT EXISTS (
           SELECT 1 FROM pg_policy p, unnest(p.polroles) AS named(role)
            WHERE p.polrelid = c.oid
              AND p.polname = '{MAINTENANCE_POLICY}'
              AND named.role <> 0
              AND pg_has_role(current_user, named.role, 'USAGE'))
     ORDER BY 1
    """
)


# Maintenance policies not yet in the indexed form. Only where org_id cannot be NULL: the
# comparison would hide such a row. ``>=`` appears in the indexed form alone.
_UNINDEXED_POLICIES = text(
    f"""
    SELECT quote_ident(c.relname)
      FROM pg_policy p
      JOIN pg_class c ON c.oid = p.polrelid
      JOIN pg_attribute a ON a.attrelid = c.oid AND a.attname = 'org_id' AND a.attnotnull
     WHERE p.polname = '{MAINTENANCE_POLICY}'
       AND pg_has_role(current_user, c.relowner, 'USAGE')
       AND pg_get_expr(p.polqual, c.oid) NOT LIKE '%>=%'
     ORDER BY 1
    """
)


class MaintenanceAccessError(RuntimeError):
    """The schema-owner connection cannot see every organization's rows."""


@contextmanager
def full_access_for_migrations(connection: Connection, *, required: bool) -> Iterator[None]:
    """Run the block's migrations with every row in sight, or raise before any of them.

    ``required`` is false when there is no migration to run: a role that cannot see everything
    (the application's, in development) may then find the schema current.

    Policies are added as the migrations protect new tables, so that a later step (or a later
    statement of the same one) reads them too. They take their indexed form at the end, when
    every column has its final definition. Each migration is a transaction of its own, and so is
    what is done here before and after them.
    """
    connection.execute(text(_FOR_THE_CONNECTION.format("on")))
    _open_hidden_tables(connection, required=required)
    connection.commit()

    def after_statement(conn: Connection, _cursor: Any, statement: str, *_: Any) -> None:
        if "ROW LEVEL SECURITY" in statement.upper():
            _open_hidden_tables(conn, required=True)

    event.listen(connection, "after_cursor_execute", after_statement)
    try:
        yield
    finally:
        event.remove(connection, "after_cursor_execute", after_statement)
    _index_policies(connection)
    connection.execute(text(_FOR_THE_CONNECTION.format("off")))
    connection.commit()


def _index_policies(connection: Connection) -> None:
    for table in connection.execute(_UNINDEXED_POLICIES).scalars().all():
        connection.exec_driver_sql(
            f"ALTER POLICY {MAINTENANCE_POLICY} ON {table} USING ({_EVERY_ORG_THROUGH_THE_INDEX})"
        )


def _open_hidden_tables(connection: Connection, *, required: bool) -> None:
    ours = [*Base.metadata.tables, *_RETIRED_TABLES]
    hidden = connection.execute(_HIDDEN_TABLES, {"tables": ours}).all()
    foreign = [name for name, owned in hidden if not owned]
    if foreign and required:
        raise MaintenanceAccessError(
            "Nothing was changed: the role running the migrations does not own "
            f"{_listed(foreign)}, and row-level security hides rows from it. Run them as the "
            "role that owns the tables (ADMIN_DATABASE_URL)."
        )
    for table in (name for name, owned in hidden if owned):
        connection.exec_driver_sql(f"DROP POLICY IF EXISTS {MAINTENANCE_POLICY} ON {table}")
        connection.exec_driver_sql(
            f"CREATE POLICY {MAINTENANCE_POLICY} ON {table} FOR ALL TO CURRENT_USER "
            f"USING ({_MAINTENANCE_IS_ON}) WITH CHECK ({_MAINTENANCE_IS_ON})"
        )


async def maintenance_problem(session: AsyncSession) -> str | None:
    """What to fix when this maintenance connection cannot see every organization's rows."""
    # The schema is current wherever this runs, so a retired name would be someone else's table.
    found = await session.execute(_HIDDEN_TABLES, {"tables": list(Base.metadata.tables)})
    hidden = [name for name, _ in found.all()]
    if not hidden:
        return None
    return (
        f"The maintenance connection cannot see the rows of {_listed(hidden)}: scheduled "
        "missions, interrupted-turn recovery, retention and Slack bots would do nothing. Set "
        "ADMIN_DATABASE_URL to the role that owns the tables and run `alembic upgrade head` "
        "with it, or give that role BYPASSRLS."
    )


async def check_maintenance_access(session: AsyncSession, *, required: bool) -> None:
    """Refuse (``required``) or warn when maintenance would run on empty results and report
    success."""
    problem = await maintenance_problem(session)
    if problem is None:
        return
    allowed = os.getenv(ALLOW_LIMITED_ENV, "").strip().lower() in ("1", "true", "yes")
    if required and not allowed:
        raise MaintenanceAccessError(f"{problem} To start anyway, set {ALLOW_LIMITED_ENV}=true.")
    logger.warning(problem)


def _listed(tables: list[str]) -> str:
    shown = ", ".join(tables[:3])
    return shown if len(tables) <= 3 else f"{shown} and {len(tables) - 3} other tables"
