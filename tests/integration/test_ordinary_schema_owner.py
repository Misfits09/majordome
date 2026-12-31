"""A schema owner that is neither superuser nor BYPASSRLS, as managed databases provide: forced
row-level security applies to it too, and neither migrations nor maintenance may lose sight of
a row."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import shutil
import subprocess
import sys
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from api.auth.access import _check_session_access
from api.bootstrap.persistence import open_persistence
from api.db.maintenance import MaintenanceAccessError, maintenance_problem
from api.db.models import Base
from api.db.session import DatabaseSessionManager
from api.db.store import PostgresSessionStore
from api.services.missions import MissionStore
from fastapi import HTTPException
from sqlalchemy import text
from sqlalchemy.engine import make_url

ADMIN_URL = os.getenv("ADMIN_DATABASE_URL", "")
REPO_ROOT = Path(__file__).resolve().parents[2]

pytestmark = pytest.mark.skipif(not ADMIN_URL, reason="ADMIN_DATABASE_URL not configured")


@dataclass
class Database:
    """One scratch database: ``admin`` is the server's superuser, ``url`` the schema owner."""

    url: str
    app_url: str
    admin: DatabaseSessionManager

    async def alembic(self, *args: str) -> str:
        """Run the command; what it logged."""
        done = await asyncio.to_thread(
            subprocess.run,
            [sys.executable, "-m", "alembic", *args],
            cwd=REPO_ROOT,
            env={**os.environ, "DATABASE_URL": self.url},
            capture_output=True,
            text=True,
        )
        assert done.returncode == 0, done.stderr[-2000:]
        return done.stderr

    async def seed(self, table: str, **values: Any) -> None:
        """Insert a row, filling the mandatory columns the test does not care about."""
        async with self.admin.session() as session:
            columns = await session.execute(
                text(
                    "SELECT column_name, data_type FROM information_schema.columns "
                    "WHERE table_name = :t AND table_schema = 'public' "
                    "AND is_nullable = 'NO' AND column_default IS NULL"
                ),
                {"t": table},
            )
            blank = {"bigint": 0, "integer": 0, "boolean": False, "json": {}, "jsonb": {}}
            row = {name: blank.get(kind, "") for name, kind in columns} | values
            await session.execute(
                text(
                    f"INSERT INTO {table} ({', '.join(row)}) SELECT {', '.join(row)} "
                    f"FROM json_populate_record(NULL::{table}, :row)"
                ),
                {"row": json.dumps(row)},
            )


# What two databases migrated one after the other do not share: identifiers and times.
UNLIKE = ("id", "created_at", "updated_at", "results_since")

MakeDatabase = Callable[[bool], Awaitable[Database]]


@pytest.fixture
async def make_database() -> AsyncIterator[MakeDatabase]:
    base = make_url(ADMIN_URL)
    server = DatabaseSessionManager(base.set(database="postgres").render_as_string(False))
    made: list[tuple[str, DatabaseSessionManager]] = []

    async def run(*statements: str, manager: DatabaseSessionManager = server) -> None:
        assert manager.engine is not None
        async with manager.engine.connect() as conn:
            autocommit = await conn.execution_options(isolation_level="AUTOCOMMIT")
            for statement in statements:
                await autocommit.execute(text(statement))

    async def make(ordinary_owner: bool) -> Database:
        name = f"mj_owner_{uuid.uuid4().hex[:8]}"
        await run(
            f"CREATE ROLE {name} LOGIN CREATEROLE CREATEDB PASSWORD 'pw'",
            f"CREATE ROLE {name}_app LOGIN PASSWORD 'pw'",
            f"CREATE DATABASE {name} OWNER {name}",
        )
        admin = DatabaseSessionManager(base.set(database=name).render_as_string(False))
        made.append((name, admin))
        owner = name if ordinary_owner else base.username
        await run(
            "CREATE EXTENSION vector",
            f"ALTER SCHEMA public OWNER TO {name}",
            f"GRANT USAGE ON SCHEMA public TO {name}_app",
            f"ALTER DEFAULT PRIVILEGES FOR ROLE {owner} IN SCHEMA public "
            f"GRANT ALL ON TABLES TO {name}_app",
            manager=admin,
        )

        def url(role: str) -> str:
            return base.set(database=name, username=role, password="pw").render_as_string(False)

        owner_url = url(name) if ordinary_owner else admin.db_url
        return Database(str(owner_url), url(f"{name}_app"), admin)

    yield make
    for name, admin in made:
        await admin.close()
        await run(
            f"DROP DATABASE IF EXISTS {name} WITH (FORCE)",
            f"DROP ROLE {name}",
            f"DROP ROLE {name}_app",
        )
    await server.close()


async def _seed_first_releases(db: Database) -> None:
    """Rows of the schema at 040 that later migrations read, rewrite or move."""
    await db.seed("organizations", id="o1", name="O", slug="o", settings={})
    await db.seed("users", id="u1", org_id="o1", email="u@o.test", name="U", role="developer")
    await db.seed(
        "sessions", id="s1", org_id="o1", user_id="u1", title="T", source="slack", created_at=5,
        updated_at=6, conversation_history=[{"role": "user", "content": "hi"}],
        metadata_json={"agent_id": "p1"},
    )  # fmt: skip
    await db.seed(
        "session_artifacts", id="a1", session_id="s1", org_id="o1", version=2, content="body"
    )
    await db.seed(
        "turn_traces", id="t1", session_id="s1", org_id="o1",
        tokens={"usage": {"cost_usd": 2_500_000}},
    )  # fmt: skip
    await db.seed("agent_personas", id="p1", org_id="o1", name="P", model="m")
    await db.seed("org_settings", id="os1", org_id="o1", domain="general",
                  config={"tool_loading": "on_demand", "kept": 1})  # fmt: skip
    await db.seed("org_settings", id="os2", org_id="o1", domain="routing", config={"x": 1})
    await db.seed(
        "byok_credentials", id="k1", org_id="o1", provider="openai", encrypted_api_key="x",
        key_fingerprint="sk-...x",
    )  # fmt: skip


async def _seed_063(db: Database) -> None:
    await db.seed(
        "scheduled_missions", id="m1", org_id="o1", user_id="u1", name="Nightly", prompt="Audit",
        cron="0 9 * * 1", timezone="UTC", git_repo="acme/web", enabled=True, next_run_at=10,
    )  # fmt: skip
    await db.seed("triggers", id="tr1", org_id="o1", name="Review", source="github_pr", filter={},
                  enabled=True)  # fmt: skip


async def _contents(db: Database) -> dict[str, list[dict[str, Any]]]:
    """Every row of every table, without what the clock or a random id decides."""
    async with db.admin.session() as session:
        names = await session.scalars(
            text("SELECT tablename FROM pg_tables WHERE schemaname = 'public'")
        )
        contents: dict[str, list[dict[str, Any]]] = {}
        for name in names.all():
            found = await session.scalars(text(f"SELECT to_jsonb(t) FROM {name} t"))
            rows = [{k: v for k, v in row.items() if k not in UNLIKE} for row in found]
            if rows:
                contents[name] = sorted(rows, key=lambda row: json.dumps(row, sort_keys=True))
    return contents


@pytest.mark.asyncio
async def test_an_ordinary_owner_migrates_every_row_a_superuser_does(
    make_database: MakeDatabase,
) -> None:
    results = []
    for ordinary in (False, True):
        db = await make_database(ordinary)
        await db.alembic("upgrade", "040_msg_reasoning_blocks")
        await _seed_first_releases(db)
        await db.alembic("upgrade", "063_team_settings_and_sandboxes")
        await _seed_063(db)
        await db.alembic("upgrade", "head")
        results.append(await _contents(db))
    by_superuser, by_owner = results
    assert {row["name"] for row in by_superuser["missions"]} == {"Nightly", "Review"}
    assert by_owner == by_superuser


@pytest.mark.asyncio
@pytest.mark.parametrize("ordinary", [False, True])
async def test_going_back_before_accepted_turns_leaves_nothing_an_older_version_cannot_read(
    make_database: MakeDatabase, ordinary: bool
) -> None:
    db = await make_database(ordinary)
    await db.alembic("upgrade", "091_turn_lifecycle")
    await db.seed("organizations", id="o1", name="O", slug="o", settings={})
    await db.seed("users", id="u1", org_id="o1", email="u@o.test", name="U")
    await db.seed("sessions", id="s1", org_id="o1", user_id="u1", title="T")
    for message_id, delivery, status in (
        ("sent", "queue", "accepted"),
        ("resume", "turn", "accepted"),
        ("read", "steer", "started"),
    ):
        await db.seed(
            "session_queued_messages", id=message_id, session_id="s1", org_id="o1",
            content="Go", delivery=delivery, status=status,
        )  # fmt: skip
    await db.seed("turn_traces", id="t2", session_id="s1", org_id="o1", status="cancelled")

    await db.alembic("downgrade", "090_session_message_turn")
    async with db.admin.session() as session:
        rows = await session.execute(text("SELECT id, status FROM session_queued_messages"))
        assert {row.id: row.status for row in rows} == {
            "sent": "pending",
            "resume": "cancelled",
            "read": "started",
        }
        trace = await session.scalar(text("SELECT status FROM turn_traces WHERE id = 't2'"))
        assert trace == "completed"
    await db.alembic("upgrade", "head")


@pytest.mark.asyncio
async def test_maintenance_sees_every_organization_and_the_application_role_none(
    make_database: MakeDatabase, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = await make_database(True)
    await db.alembic("upgrade", "063_team_settings_and_sandboxes")
    await db.seed("organizations", id="o1", name="O", slug="o", settings={})
    await db.seed("users", id="u1", org_id="o1", email="u@o.test", name="U")
    await _seed_063(db)
    await db.alembic("upgrade", "head")

    app = DatabaseSessionManager(db.app_url)
    tenantless = DatabaseSessionManager(db.url)
    monkeypatch.setenv("ADMIN_DATABASE_URL", db.url)
    owner = DatabaseSessionManager.for_maintenance(db.app_url)
    try:
        for manager in (app, tenantless):
            async with manager.session() as session:
                assert await session.scalar(text("SELECT count(*) FROM missions")) == 0
        async with app.session() as session:
            # The setting alone opens nothing: the policy names the schema owner.
            await session.execute(text("SELECT set_config('app.maintenance', 'on', true)"))
            assert await session.scalar(text("SELECT count(*) FROM missions")) == 0
        claimed = await MissionStore(app).claim_due(owner)
        assert [mission.name for mission in claimed] == ["Nightly"]
    finally:
        for manager in (app, tenantless, owner):
            await manager.close()


@pytest.mark.asyncio
async def test_one_role_for_everything_still_reads_only_its_organization_through_the_index(
    make_database: MakeDatabase,
) -> None:
    db = await make_database(True)
    await db.alembic("upgrade", "head")
    for org in ("o1", "o2"):
        await db.seed("organizations", id=org, name=org, slug=org, settings={})
        await db.seed("users", id=f"u-{org}", org_id=org, email=f"u@{org}.test", name="U")
        await db.seed("sessions", id=f"s-{org}", org_id=org, user_id=f"u-{org}", title="T")

    one_role = DatabaseSessionManager(db.url)
    try:
        async with one_role.session(tenant_org_id="o1") as session:
            found = await session.scalars(text("SELECT id FROM sessions"))
            assert found.all() == ["s-o1"]
            # Even a table of two rows must not be read whole: only an index condition is left.
            await session.execute(text("SET LOCAL enable_seqscan = off"))
            plan = "\n".join((await session.scalars(text("EXPLAIN SELECT * FROM sessions"))).all())
            assert "Index Cond: ((org_id)::text = current_setting" in plan, plan
        owner = DatabaseSessionManager(db.url, maintenance=True)
        try:
            async with owner.session() as session:
                assert await session.scalar(text("SELECT count(*) FROM sessions")) == 2
        finally:
            await owner.close()
        async with db.admin.session() as session:
            unindexed = await session.scalars(
                text(
                    "SELECT tablename FROM pg_policies WHERE policyname = 'schema_owner_maintenance' "
                    "AND qual NOT LIKE '%>=%'"
                )
            )
            assert unindexed.all() == []
    finally:
        await one_role.close()


@pytest.mark.asyncio
async def test_production_does_not_start_on_a_maintenance_connection_that_sees_nothing(
    make_database: MakeDatabase, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = await make_database(True)
    await db.alembic("upgrade", "head")
    monkeypatch.setenv("ENVIRONMENT", "production")
    monkeypatch.setenv("ENCRYPTION_MASTER_KEY", "k" * 40)
    monkeypatch.delenv("MAJORDOME_ALLOW_LIMITED_MAINTENANCE", raising=False)
    monkeypatch.setenv("ADMIN_DATABASE_URL", db.app_url)
    with pytest.raises(MaintenanceAccessError, match="ADMIN_DATABASE_URL"):
        await open_persistence(db.app_url)

    monkeypatch.setenv("MAJORDOME_ALLOW_LIMITED_MAINTENANCE", "true")
    allowed = await open_persistence(db.app_url)
    assert allowed.db_manager is not None
    await allowed.db_manager.close()

    monkeypatch.delenv("MAJORDOME_ALLOW_LIMITED_MAINTENANCE")
    monkeypatch.setenv("ADMIN_DATABASE_URL", db.url)
    opened = await open_persistence(db.app_url)
    assert opened.db_manager is not None
    await opened.db_manager.close()


@pytest.mark.asyncio
async def test_migrating_with_a_role_that_does_not_own_the_tables_stops_first(
    make_database: MakeDatabase,
) -> None:
    db = await make_database(False)
    await db.alembic("upgrade", "063_team_settings_and_sandboxes")
    await db.seed("organizations", id="o1", name="O", slug="o", settings={})
    await db.seed("users", id="u1", org_id="o1", email="u@o.test", name="U")
    await _seed_063(db)
    outsider = Database(db.app_url, db.app_url, db.admin)
    with pytest.raises(AssertionError, match="Nothing was changed"):
        await outsider.alembic("upgrade", "head")
    async with db.admin.session() as session:
        assert await session.scalar(text("SELECT count(*) FROM scheduled_missions")) == 1


@pytest.mark.asyncio
async def test_tables_that_are_not_majordomes_are_left_alone(
    make_database: MakeDatabase,
) -> None:
    db = await make_database(True)
    await db.alembic("upgrade", "head")
    async with db.admin.session() as session:
        protected = await session.scalars(
            text(
                "SELECT relname FROM pg_class WHERE relrowsecurity "
                "AND relnamespace = 'public'::regnamespace"
            )
        )
        # A table missing from the models would get no maintenance policy.
        assert set(protected.all()) <= set(Base.metadata.tables)
        # Someone else's tables in the same database: one of the schema owner's, one not.
        owner = make_url(db.url).username
        for statement in (
            "CREATE TABLE theirs (id int)",
            "ALTER TABLE theirs ENABLE ROW LEVEL SECURITY",
            "ALTER TABLE theirs FORCE ROW LEVEL SECURITY",
            f"ALTER TABLE theirs OWNER TO {owner}",
            "CREATE TABLE foreign_owned (id int)",
            "ALTER TABLE foreign_owned ENABLE ROW LEVEL SECURITY",
        ):
            await session.execute(text(statement))
    await db.alembic("downgrade", "-1")
    await db.alembic("upgrade", "head")

    maintenance = DatabaseSessionManager(db.url, maintenance=True)
    try:
        async with maintenance.session() as session:
            assert await maintenance_problem(session) is None
            policies = await session.scalars(
                text(
                    "SELECT tablename FROM pg_policies "
                    "WHERE tablename IN ('theirs', 'foreign_owned')"
                )
            )
            assert policies.all() == []
    finally:
        await maintenance.close()


@pytest.mark.asyncio
async def test_the_documented_backup_command_dumps_every_row(make_database: MakeDatabase) -> None:
    if shutil.which("pg_dump") is None:
        pytest.skip("pg_dump is not installed")
    db = await make_database(True)
    await db.alembic("upgrade", "head")
    await db.seed("organizations", id="o1", name="O", slug="o", settings={})
    await db.seed("users", id="u1", org_id="o1", email="u@o.test", name="U")
    await db.seed("sessions", id="s-dumped", org_id="o1", user_id="u1", title="T")
    dumped = await asyncio.to_thread(
        subprocess.run,
        ["pg_dump", "--enable-row-security", "--dbname", db.url.replace("+asyncpg", "")],
        env={**os.environ, "PGOPTIONS": "-c app.maintenance=on"},
        capture_output=True,
        text=True,
    )
    assert dumped.returncode == 0, dumped.stderr
    assert "s-dumped" in dumped.stdout


def _said(author: str, content: str, role: str = "user") -> dict[str, str]:
    return {"role": role, "content": content, "author_user_id": author}


@pytest.mark.asyncio
async def test_linked_members_keep_the_chat_threads_they_wrote_in(
    make_database: MakeDatabase,
) -> None:
    """A private channel's thread, owned by the guest who began it, stays open to the members who
    asked in it before the upgrade; to nobody the session does not prove was there."""
    db = await make_database(True)
    await db.alembic("upgrade", "088_queued_message_limits")
    guest = "teams:t1:g"
    for org in ("o1", "o2"):
        await db.seed("organizations", id=org, name=org, slug=org, settings={})
    for user in (guest, "ada", "bob", "web", "unlinked", "reader"):
        await db.seed("users", id=user, org_id="o1", email=f"{user}@o.test", name=user)
    await db.seed("users", id="other", org_id="o2", email="other@o.test", name="other")
    for user, org, platform in (
        ("ada", "o1", "teams"),
        ("bob", "o1", "teams"),
        ("web", "o1", "teams"),
        ("reader", "o1", "discord"),
        ("other", "o2", "teams"),
    ):
        await db.seed(
            "chat_links", org_id=org, platform=platform, chat_user_id=user, member_id=user
        )
    history = [
        _said(guest, "[Speaker: G] look"),
        _said("ada", "[Speaker: Ada] fix it"),
        _said("ada", "[Speaker: Ada] and test it"),
        _said("web", "written from the web app"),
        _said("unlinked", "[Speaker: U] hello"),
        _said("reader", "[Speaker: R] known on another platform"),
        _said("other", "[Speaker: O] of another organization"),
        _said("bob", "[Speaker: Bob] quoted", role="assistant"),
    ]
    thread = {"chat_platform": "teams", "chat_direct": False, "link_access": True}
    sessions: dict[str, tuple[str, dict[str, Any]]] = {
        "thread": ("chat", {**thread, "collaborators": ["shared-with"]}),
        "direct": ("chat", {**thread, "chat_direct": True}),
        "fork": ("chat", {**thread, "forked_from": {"session_id": "thread"}}),
        "web": ("web_ui", thread),
    }
    for name, (source, metadata) in sessions.items():
        await db.seed(
            "sessions", id=name, org_id="o1", user_id=guest, title=name, source=source,
            updated_at=6, conversation_history=history, metadata_json=metadata,
        )  # fmt: skip

    await db.alembic("upgrade", "head")

    app = DatabaseSessionManager(db.app_url)
    store = PostgresSessionStore(app)

    async def may_open(name: str) -> set[str]:
        record = await store.get_session(name, "o1")
        assert record is not None and record.updated_at == 6
        allowed = set()
        for user in ("ada", "bob", "web", "unlinked", "reader", "other", "shared-with"):
            with contextlib.suppress(HTTPException):
                _check_session_access(record, user, ["developer"])
                allowed.add(user)
        return allowed

    try:
        assert await may_open("thread") == {"ada", "shared-with"}
        for untouched in ("direct", "fork", "web"):
            assert await may_open(untouched) == set(), untouched
    finally:
        await app.close()


@pytest.mark.asyncio
async def test_stand_in_vectors_of_earlier_releases_are_dropped_and_a_models_are_kept(
    make_database: MakeDatabase,
) -> None:
    db = await make_database(True)
    await db.alembic("upgrade", "093_model_call_estimates")
    await db.seed("organizations", id="o1", name="O", slug="o", settings={})
    await db.seed("users", id="u1", org_id="o1", email="u@o.test", name="U")
    word_hash = [1.0] + [0.0] * 1535
    from_a_model = [0.6, -0.8] + [0.0] * 1534
    for memory_id, vector in (("stand-in", word_hash), ("real", from_a_model)):
        await db.seed(
            "memories", id=memory_id, org_id="o1", user_id="u1", scope="user", kind="fact",
            content=memory_id, embedding=str(vector),
        )  # fmt: skip
        await db.seed(
            "code_embeddings", id=memory_id, org_id="o1", model="m", content_hash=memory_id,
            embedding=str(vector),
        )  # fmt: skip

    await db.alembic("upgrade", "head")

    async with db.admin.session() as session:
        rows = await session.execute(text("SELECT id, embedding IS NULL AS none FROM memories"))
        assert {row.id: row.none for row in rows} == {"stand-in": True, "real": False}
        # The code cache has nothing to find by words: a stand-in is embedded again when needed.
        cached = await session.execute(text("SELECT id FROM code_embeddings"))
        assert cached.scalars().all() == ["real"]
