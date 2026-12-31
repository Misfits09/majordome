#!/usr/bin/env python3
"""Make a database restored with ``pg_restore`` usable by the API, and prove that it is.

    python scripts/finish_restore.py <restored database>

Run it where the API runs (``kubectl exec`` or ``docker compose run`` on the backend): it takes the
server, the roles and the master key from the same environment and changes only the database name.
As the schema owner it gives the API's role its rights, which a dump restored with
``--no-privileges`` lacks, and applies the migrations this release adds. Then, as the API's role, it
checks the schema, that one organization's sessions are readable and nobody else's are, and that
the stored secrets open with the configured keys. Nothing but the named database is touched.

Exit codes: 0 when the API can be pointed at it, 1 when a check failed, 2 when it could not run.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
from dataclasses import dataclass
from pathlib import Path

# `specifications` is a folder of the repository (and of the image), not an installed package.
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from api.db.alembic_config import upgrade_to_head
from api.db.schema import assert_schema_current, current_revision
from api.db.session import DatabaseSessionManager
from api.services.resealing import reseal
from config_engine.crypto import CredentialCipher
from sqlalchemy import make_url, text
from sqlalchemy.engine import URL

NOBODY = "no-such-organization"
# As deploy/docker-compose.prod.yml and the chart grant them to a new database: rows, never tables.
_GRANTS = (
    "GRANT CONNECT ON DATABASE {database} TO {role}",
    "GRANT USAGE ON SCHEMA public TO {role}",
    "GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO {role}",
    "GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO {role}",
    "ALTER DEFAULT PRIVILEGES IN SCHEMA public"
    " GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO {role}",
    "ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT USAGE, SELECT ON SEQUENCES TO {role}",
)


@dataclass(frozen=True)
class Target:
    owner: URL
    api: URL

    @classmethod
    def from_environment(cls, database: str) -> Target | None:
        api = os.getenv("DATABASE_URL")
        owner = os.getenv("ADMIN_DATABASE_URL") or api
        if not api or not owner:
            return None
        urls = [
            make_url(url).set(drivername="postgresql+asyncpg", database=database)
            for url in (owner, api)
        ]
        return cls(owner=urls[0], api=urls[1])


def _connect(url: URL, *, maintenance: bool = False) -> DatabaseSessionManager:
    return DatabaseSessionManager(url.render_as_string(False), maintenance=maintenance)


async def grant(target: Target) -> None:
    if target.api.username == target.owner.username:
        return
    owner = _connect(target.owner)
    try:
        async with owner.session() as session:
            quote = (await session.connection()).dialect.identifier_preparer.quote_identifier
            names = {
                "database": quote(str(target.owner.database)),
                "role": quote(str(target.api.username)),
            }
            for statement in _GRANTS:
                await session.execute(text(statement.format(**names)))
    finally:
        await owner.close()


async def problems_found(target: Target) -> list[str]:
    problems = []
    owner, api = _connect(target.owner, maintenance=True), _connect(target.api)
    try:
        await assert_schema_current(api)
        async with owner.session() as session:
            busiest = (
                await session.execute(
                    text(
                        "SELECT org_id, count(*) FROM sessions"
                        " GROUP BY org_id ORDER BY 2 DESC LIMIT 1"
                    )
                )
            ).first()
            organizations = await session.scalar(text("SELECT count(*) FROM organizations"))
        print(f"schema: {await current_revision(api)}")
        print(f"organizations: {organizations}")
        if busiest is None:
            print(
                "sessions: none. If the platform had some, the dump was taken by a role that "
                "row-level security applies to: see 'Backup commands' in the documentation."
            )
        else:
            read = await _sessions_seen(api, busiest[0])
            print(f"sessions of the largest organization, read as the API: {read} of {busiest[1]}")
            if read != busiest[1]:
                problems.append("the API's role does not read an organization's own sessions")
            if await _sessions_seen(api, NOBODY):
                problems.append(
                    f"row-level security does not hold the role {target.api.username} back"
                )
        report = await reseal(owner, CredentialCipher(), apply=False)
        print(f"stored secrets: {report.scanned}, of which unreadable: {len(report.unreadable)}")
        if report.unreadable:
            problems.append(
                "some secrets open with none of ENCRYPTION_MASTER_KEY, ENCRYPTION_PREVIOUS_KEYS "
                "and CREDENTIALS_ENCRYPTION_KEY: set the keys that were in use when the dump was "
                "taken"
            )
    finally:
        await owner.close()
        await api.close()
    return problems


async def _sessions_seen(api: DatabaseSessionManager, org_id: str) -> int:
    async with api.session(tenant_org_id=org_id) as session:
        return int(await session.scalar(text("SELECT count(*) FROM sessions")) or 0)


async def finish(target: Target) -> int:
    await grant(target)
    await asyncio.to_thread(upgrade_to_head, target.owner.render_as_string(False))
    problems = await problems_found(target)
    for problem in problems:
        print(f"PROBLEM: {problem}", file=sys.stderr)
    if not problems:
        print(f"{target.api.database} is ready for the API.")
    return 1 if problems else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("database", help="the name of the database that pg_restore filled")
    target = Target.from_environment(parser.parse_args(argv).database)
    if target is None or not os.getenv("ENCRYPTION_MASTER_KEY"):
        print("Set DATABASE_URL, ADMIN_DATABASE_URL and ENCRYPTION_MASTER_KEY.", file=sys.stderr)
        return 2
    try:
        return asyncio.run(finish(target))
    except Exception as err:
        print(f"PROBLEM: {err}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
