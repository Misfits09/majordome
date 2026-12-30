"""The restore runbook ends with a database the API runs on, and the drill harms nothing."""

from __future__ import annotations

import asyncio
import os
import shutil
import subprocess
import sys
import uuid
from collections.abc import AsyncIterator
from pathlib import Path

import pytest
from api.db.session import DatabaseSessionManager
from api.services.metrics import _ping_database
from config_engine.crypto import CredentialCipher
from sqlalchemy import text
from sqlalchemy.engine import URL, make_url

from scripts import dr_drill

ADMIN_URL = os.getenv("ADMIN_DATABASE_URL", "")
REPO_ROOT = Path(__file__).resolve().parents[2]
KEY = "invented-master-key-of-the-old-server"

pytestmark = pytest.mark.skipif(not ADMIN_URL, reason="ADMIN_DATABASE_URL not configured")


@pytest.fixture
async def server() -> AsyncIterator[DatabaseSessionManager]:
    url = make_url(ADMIN_URL).set(database="postgres")
    manager = DatabaseSessionManager(url.render_as_string(False))
    yield manager
    await manager.close()


async def _on_the_server(server: DatabaseSessionManager, *statements: str) -> list[str]:
    assert server.engine is not None
    async with server.engine.execution_options(isolation_level="AUTOCOMMIT").connect() as conn:
        for statement in statements[:-1]:
            await conn.execute(text(statement))
        result = await conn.execute(text(statements[-1]))
        return [str(row[0]) for row in result] if result.returns_rows else []


async def _run(*command: str, **env: str) -> tuple[int, str]:
    done = await asyncio.to_thread(
        subprocess.run,
        [sys.executable, *command],
        cwd=REPO_ROOT,
        env=os.environ | env,
        capture_output=True,
        text=True,
    )
    return done.returncode, done.stdout + done.stderr


@pytest.mark.skipif(shutil.which("pg_dump") is None, reason="no PostgreSQL client")
async def test_the_drill_leaves_a_database_someone_restored_alone(
    server: DatabaseSessionManager,
) -> None:
    """``majordome_restore`` is the name the runbook gave the database it puts in service."""
    names = "SELECT datname FROM pg_database WHERE datname LIKE 'majordome_drill%'"
    already = await _on_the_server(server, names)
    in_service = "SELECT oid FROM pg_database WHERE datname = 'majordome_restore'"
    ours = not await _on_the_server(server, in_service)
    if ours:
        await _on_the_server(server, "CREATE DATABASE majordome_restore")
    try:
        before = await _on_the_server(server, in_service)
        address = make_url(ADMIN_URL).set(drivername="postgresql", database=None)
        status, output = await _run(
            "scripts/dr_drill.py", "--admin-url", address.render_as_string(False)
        )
        assert status == 0, output[-3000:]
        assert await _on_the_server(server, in_service) == before
        assert await _on_the_server(server, names) == already
    finally:
        if ours:
            await _on_the_server(server, "DROP DATABASE majordome_restore")


@pytest.mark.skipif(shutil.which("pg_dump") is None, reason="no PostgreSQL client")
def test_a_backup_is_restored_by_an_owner_who_is_no_superuser(tmp_path: Path) -> None:
    """Managed databases: a superuser installs the extension, and the owner may not touch it."""
    admin = dr_drill.Server(ADMIN_URL)
    owner = f"{admin.prefix}_owner"
    source, restored = (admin.create_database(purpose) for purpose in ("source", "restored"))
    admin.sql(f"CREATE ROLE {owner} LOGIN PASSWORD 'invented' NOSUPERUSER")
    try:
        admin.alembic(source, "upgrade", "head")
        dr_drill._seed(admin, source, KEY)
        admin.sql(f'ALTER DATABASE "{restored}" OWNER TO {owner}')
        admin.sql("CREATE EXTENSION vector", restored)
        saved = dr_drill.dump(admin, source, tmp_path)

        dr_drill.restore(
            dr_drill.Server(f"postgresql://{owner}:invented@{admin.address}"), saved, restored
        )
        for held in (
            "SELECT id FROM sessions",
            # What a rollback to the release before relies on.
            "SELECT obj_description('alembic_version'::regclass)",
        ):
            assert admin.sql(held, source) == admin.sql(held, restored) != ""
    finally:
        admin.clean_up()
        admin.sql(f"DROP ROLE {owner}")


async def test_a_restored_database_is_given_to_the_api_only_once_it_can_use_it(
    server: DatabaseSessionManager,
) -> None:
    """What ``pg_restore --no-owner --no-privileges`` leaves: every table, and no right on them for
    the API. The owner is an ordinary role, as managed databases have it."""
    name = f"majordome_restored_{uuid.uuid4().hex[:8]}"
    roles = {role: f"{name}_{role}" for role in ("owner", "api")}
    base = make_url(ADMIN_URL)

    def url_of(role: str, database: str = name) -> URL:
        return base.set(database=database, username=roles[role], password="invented")

    await _on_the_server(
        server,
        *(f"CREATE ROLE {role} LOGIN PASSWORD 'invented' NOSUPERUSER" for role in roles.values()),
        f"CREATE DATABASE {name} OWNER {roles['owner']}",
    )
    admin = DatabaseSessionManager(base.set(database=name).render_as_string(False))
    owner = DatabaseSessionManager(url_of("owner").render_as_string(False), maintenance=True)
    api = DatabaseSessionManager(url_of("api").render_as_string(False))
    # The environment of the running API, which still names the database that was lost.
    environment = {
        "DATABASE_URL": url_of("api", "lost").render_as_string(False),
        "ADMIN_DATABASE_URL": url_of("owner", "lost").render_as_string(False),
        "ENCRYPTION_PREVIOUS_KEYS": "",
    }
    try:
        async with admin.session() as session:
            await session.execute(text("CREATE EXTENSION vector"))
        status, output = await _run(
            "-m", "alembic", "upgrade", "head", DATABASE_URL=owner.db_url or ""
        )
        assert status == 0, output[-3000:]
        async with owner.session() as session:
            for statement in (
                "INSERT INTO organizations (id, name, slug, settings, created_at)"
                " VALUES ('o1', 'One', 'one', '{}', 0)",
                "INSERT INTO webhook_secrets (org_id, encrypted_secret, fingerprint, created_at)"
                f" VALUES ('o1', '{CredentialCipher(KEY).encrypt('invented')}', 'f', 0)",
            ):
                await session.execute(text(statement))
        assert (await _ping_database(api))[0] is False, "ready, and unable to read a table"

        command = ("scripts/finish_restore.py", name)
        status, output = await _run(*command, **environment, ENCRYPTION_MASTER_KEY="another-key")
        assert status == 1 and "ENCRYPTION_PREVIOUS_KEYS" in output, output[-3000:]

        status, output = await _run(*command, **environment, ENCRYPTION_MASTER_KEY=KEY)
        assert status == 0, output[-3000:]
        assert (await _ping_database(api))[0] is True
    finally:
        for manager in (admin, owner, api):
            await manager.close()
        await _on_the_server(
            server,
            f"DROP DATABASE {name} WITH (FORCE)",
            *(f"DROP ROLE {role}" for role in roles.values()),
        )
