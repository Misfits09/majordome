"""Which releases a schema serves: the one it was made for, and one that is being rolled back to.

A migration that only adds (``expand_only = True`` in its script) leaves everything the code before
it uses. So the oldest code that can use a schema is the one that came with the last migration that
is not marked so. An older build cannot read the scripts of a newer one: each migration run writes
that revision into the database, as the comment of ``alembic_version`` (a dump carries it, and the
application's role reads it without a grant).
"""

from __future__ import annotations

import re

from alembic.script import ScriptDirectory
from alembic.util.exc import CommandError
from sqlalchemy import text
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import AsyncSession

_WRITTEN = "Usable by Majordome from revision "
_READ = text("SELECT obj_description(to_regclass('public.alembic_version'), 'pg_class')")
_MAY_WRITE = text(
    "SELECT pg_has_role(current_user, relowner, 'USAGE') FROM pg_class "
    "WHERE oid = to_regclass('public.alembic_version')"
)


class SchemaTooNewError(CommandError):
    """A newer release changed the schema in a way this build cannot follow."""


def knows(script: ScriptDirectory, revision: str) -> bool:
    return any(known.revision == revision for known in script.walk_revisions())


def oldest_code_for(script: ScriptDirectory, revision: str) -> str:
    """The revision of the oldest build that finds in this schema all it uses."""
    while True:
        migration = script.get_revision(revision)
        before = migration.down_revision
        if not getattr(migration.module, "expand_only", False) or not isinstance(before, str):
            return revision
        revision = before


def _parse(comment: str | None) -> str | None:
    found = re.fullmatch(rf"{_WRITTEN}(\w+)", comment or "")
    return found[1] if found else None


def record_oldest_code(connection: Connection, script: ScriptDirectory, revision: str) -> None:
    """Write it for the builds that will not know ``revision``; nothing for a role that may not."""
    oldest = oldest_code_for(script, revision)
    if _parse(connection.scalar(_READ)) == oldest or not connection.scalar(_MAY_WRITE):
        return
    connection.exec_driver_sql(f"COMMENT ON TABLE alembic_version IS '{_WRITTEN}{oldest}'")


def _check(script: ScriptDirectory, revision: str, oldest: str | None) -> None:
    if oldest is not None and knows(script, oldest):
        return
    needs = f"code from revision {oldest} on" if oldest else "a newer release"
    raise SchemaTooNewError(
        f"The database schema is at revision {revision}, which this build does not have, and it "
        f"needs {needs}. Deploy the release that made it, or, to go back, run `alembic downgrade` "
        f"to {script.get_current_head()} with that release's image first."
    )


def check_newer_schema(connection: Connection, script: ScriptDirectory, revision: str) -> None:
    """Raise unless this build can use the schema of a release it does not know."""
    _check(script, revision, _parse(connection.scalar(_READ)))


async def check_newer_schema_async(
    session: AsyncSession, script: ScriptDirectory, revision: str
) -> None:
    _check(script, revision, _parse(await session.scalar(_READ)))
