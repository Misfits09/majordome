"""Migrating a database that is in use, and going back one release without touching the schema."""

from __future__ import annotations

import asyncio
import contextlib
import os
import shutil
import subprocess
import sys
import time
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path

import pytest
from api.db.schema import SchemaNotMigratedError, assert_schema_current, current_revision
from api.db.session import DatabaseSessionManager
from sqlalchemy import text
from sqlalchemy.engine import make_url

from tests.support.migrations import head_revision as this_build

ADMIN_URL = os.getenv("ADMIN_DATABASE_URL", "")
REPO_ROOT = Path(__file__).resolve().parents[2]
MIGRATE = REPO_ROOT / "deploy" / "docker" / "migrate.sh"

pytestmark = pytest.mark.skipif(not ADMIN_URL, reason="ADMIN_DATABASE_URL not configured")


@dataclass
class Release:
    """A build: this one, or a later one made of it and more migrations."""

    root: Path

    def adds(self, revision: str, after: str | None, upgrade: str, *, expand_only: bool) -> None:
        (self.root / "migrations" / "versions" / f"{revision}.py").write_text(
            "from alembic import op\n"
            f"revision = {revision!r}\ndown_revision = {after!r}\n"
            f"expand_only = {expand_only}\n"
            f"def upgrade():\n    op.execute({upgrade!r})\n"
            "def downgrade():\n    pass\n"
        )

    def start(self, url: str, *command: str, **env: str) -> subprocess.Popen[str]:
        return subprocess.Popen(
            command or (sys.executable, "-m", "alembic", "upgrade", "head"),
            cwd=self.root,
            env={
                **os.environ,
                "PATH": f"{Path(sys.executable).parent}{os.pathsep}{os.environ['PATH']}",
                "PYTHONPATH": os.pathsep.join([str(REPO_ROOT / "apps/api/src"), str(REPO_ROOT)]),
                "DATABASE_URL": url,
                "ADMIN_DATABASE_URL": url,
                **env,
            },
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )

    async def run(self, url: str, *command: str, **env: str) -> tuple[int, str]:
        process = self.start(url, *command, **env)
        output, _ = await asyncio.to_thread(process.communicate, timeout=90)
        return process.returncode, output


@pytest.fixture
def next_release(tmp_path: Path) -> Release:
    shutil.copytree(REPO_ROOT / "migrations", tmp_path / "migrations")
    shutil.copy(REPO_ROOT / "alembic.ini", tmp_path)
    return Release(tmp_path)


@pytest.fixture
async def database() -> AsyncIterator[tuple[str, DatabaseSessionManager]]:
    """A scratch database at this build's schema."""
    name = f"majordome_live_{uuid.uuid4().hex[:8]}"
    base = make_url(ADMIN_URL)
    server = DatabaseSessionManager(base.set(database="postgres").render_as_string(False))
    assert server.engine is not None
    autocommit = server.engine.execution_options(isolation_level="AUTOCOMMIT")
    async with autocommit.connect() as conn:
        await conn.execute(text(f'CREATE DATABASE "{name}"'))
    url = base.set(database=name).render_as_string(False)
    status, output = await Release(REPO_ROOT).run(url)
    assert status == 0, output[-2000:]
    manager = DatabaseSessionManager(url)
    yield url, manager
    await manager.close()
    async with autocommit.connect() as conn:
        await conn.execute(text(f'DROP DATABASE "{name}" WITH (FORCE)'))
    await server.close()


async def test_a_migration_waiting_for_a_table_does_not_hold_up_the_application(
    database: tuple[str, DatabaseSessionManager], next_release: Release
) -> None:
    url, manager = database
    next_release.adds(
        "900_wider", this_build(), "ALTER TABLE sessions ADD COLUMN later text", expand_only=True
    )
    async with manager.session() as long_report:
        await long_report.execute(text("SELECT count(*) FROM sessions"))
        migration = next_release.start(url, MAJORDOME_MIGRATION_LOCK_TIMEOUT_SECONDS="1")
        waited = []
        # Longer than the migration needs to start and to give up its place once.
        until = time.monotonic() + 8
        while time.monotonic() < until:
            asked = time.monotonic()
            async with manager.session() as someone:
                await asyncio.wait_for(someone.execute(text("SELECT id FROM sessions")), 10)
            waited.append(time.monotonic() - asked)
            await asyncio.sleep(0.05)
        assert migration.poll() is None, migration.communicate()[0][-2000:]

    output, _ = await asyncio.to_thread(migration.communicate, timeout=60)
    assert migration.returncode == 0, output[-2000:]
    assert await current_revision(manager) == "900_wider"
    assert max(waited) > 0.5, "the migration never queued for the table"
    assert max(waited) < 3


async def test_a_failing_migration_keeps_the_ones_before_it(
    database: tuple[str, DatabaseSessionManager], next_release: Release
) -> None:
    url, manager = database
    next_release.adds("900_first", this_build(), "CREATE TABLE first (id int)", expand_only=True)
    next_release.adds("901_broken", "900_first", "SELECT 1 / 0", expand_only=True)

    status, output = await next_release.run(url)

    assert status != 0 and "division by zero" in output
    assert await current_revision(manager) == "900_first"


async def test_the_previous_release_runs_on_a_schema_that_only_gained_things(
    database: tuple[str, DatabaseSessionManager], next_release: Release
) -> None:
    url, manager = database
    next_release.adds("900_wider", this_build(), "CREATE TABLE wider (id int)", expand_only=True)
    next_release.adds("901_more", "900_wider", "CREATE TABLE more (id int)", expand_only=True)
    status, output = await next_release.run(url)
    assert status == 0, output[-2000:]

    # What its container does first, then what its API checks.
    status, output = await Release(REPO_ROOT).run(url, "bash", str(MIGRATE))
    assert status == 0, output[-2000:]
    await assert_schema_current(manager)
    assert await current_revision(manager) == "901_more"


@pytest.mark.parametrize("declared", [True, False])
async def test_the_previous_release_refuses_a_schema_that_lost_what_it_uses(
    database: tuple[str, DatabaseSessionManager], next_release: Release, declared: bool
) -> None:
    url, manager = database
    drop = "DROP TABLE slack_workspace_quotas"
    next_release.adds("900_drop", this_build(), drop, expand_only=False)
    if not declared:
        script = next_release.root / "migrations" / "versions" / "900_drop.py"
        script.write_text(script.read_text().replace("expand_only = False\n", ""))
    next_release.adds("901_wider", "900_drop", "CREATE TABLE wider (id int)", expand_only=True)
    status, output = await next_release.run(url)
    assert status == 0, output[-2000:]

    began = time.monotonic()
    status, output = await Release(REPO_ROOT).run(url, "bash", str(MIGRATE))
    assert status != 0 and "901_wider" in output
    assert time.monotonic() - began < 30, "it waited for a database that will not change"
    with pytest.raises(SchemaNotMigratedError, match="901_wider"):
        await assert_schema_current(manager)


async def test_an_index_is_built_beside_a_long_transaction_without_giving_up(
    database: tuple[str, DatabaseSessionManager], next_release: Release
) -> None:
    """PostgreSQL makes such a build wait for every older transaction; nothing queues behind it."""
    url, manager = database
    script = next_release.root / "migrations" / "versions" / "900_index.py"
    next_release.adds("900_index", this_build(), "", expand_only=True)
    script.write_text(
        "from api.db.online_indexes import build_indexes_online\n"
        + script.read_text().replace(
            "op.execute('')", "build_indexes_online({'ix_later': 'sessions (title)'})"
        )
    )
    async with manager.session() as writer:
        await writer.execute(text("LOCK TABLE sessions IN ROW EXCLUSIVE MODE"))
        migration = next_release.start(url, MAJORDOME_MIGRATION_LOCK_TIMEOUT_SECONDS="1")
        with contextlib.suppress(subprocess.TimeoutExpired):
            await asyncio.to_thread(migration.wait, 8)
        assert migration.poll() is None, migration.communicate()[0][-2000:]
    output, _ = await asyncio.to_thread(migration.communicate, timeout=60)
    assert migration.returncode == 0, output[-2000:]
    assert "trying again" not in output
