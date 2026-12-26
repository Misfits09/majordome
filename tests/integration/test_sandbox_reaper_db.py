"""The jobs that run outside any request still find their sessions on PostgreSQL.

The idle reaper and the snapshot before a pause know a session id and no organization, and
forced row-level security hides every row from such a query: a live session read as deleted
had its workspace purged, and the snapshot an organization asked for was never taken.
"""

from __future__ import annotations

import asyncio
import os
import time
import uuid
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import docker.errors
import pytest
from agent_core.subagent_worktree import child_sandbox_id
from api.bootstrap import background
from api.db.maintenance import MaintenanceAccessError
from api.db.session import DatabaseSessionManager, current_tenant_org_id
from api.db.store import PostgresSessionStore
from api.services import workspace_snapshots
from api.services.sandbox_sessions import live_sessions
from api.services.settings import save_org_config
from sandbox_driver.docker_driver import DockerSandboxDriver
from sandbox_driver.fake_driver import FakeSandboxDriver

from specifications.interfaces.session import SessionRecord

pytestmark = pytest.mark.skipif(
    not os.getenv("TEST_DATABASE_URL"), reason="needs a disposable PostgreSQL"
)
ORG = "test_org"


def _record(session_id: str) -> SessionRecord:
    return SessionRecord(
        session_id=session_id, tenant_org_id=ORG, tenant_user_id="test_user", title="t"
    )


async def _create(store: PostgresSessionStore, session_id: str) -> None:
    token = current_tenant_org_id.set(ORG)
    try:
        await store.create_session(_record(session_id))
    finally:
        current_tenant_org_id.reset(token)


@pytest.fixture
async def managers() -> Any:
    app = DatabaseSessionManager(os.environ["TEST_DATABASE_URL"])
    admin = DatabaseSessionManager.for_maintenance(os.environ["TEST_DATABASE_URL"])
    yield app, admin
    await app.close()
    await admin.close()


async def test_the_reaper_keeps_a_live_session_and_purges_a_deleted_one(
    managers: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    app_manager, admin = managers
    store = PostgresSessionStore(app_manager)
    live, deleted = f"live_{uuid.uuid4().hex[:8]}", f"gone_{uuid.uuid4().hex[:8]}"
    await _create(store, live)

    client = MagicMock()
    client.containers.get.side_effect = docker.errors.NotFound("hibernated")
    volumes: dict[str, MagicMock] = {}
    client.volumes.get.side_effect = lambda name: volumes.setdefault(name, MagicMock())
    driver = DockerSandboxDriver(client=client)
    driver.inactivity_cleanup_seconds = 60
    driver.inactivity_pause_seconds = 10**9
    driver._last_activity = {live: time.time() - 3600, deleted: time.time() - 3600}
    monkeypatch.setattr(background, "cluster_bus_enabled", lambda: False)
    app = SimpleNamespace(state=SimpleNamespace(session_store=store))
    core = SimpleNamespace(sandbox_driver=driver, db_manager=app_manager, cluster_dsn="")

    services = background.BackgroundServices(app, core)  # type: ignore[arg-type]
    monkeypatch.setattr(background, "SANDBOX_REAPER_SECONDS", 0.05)
    services._start_sandbox_reaper(admin)
    try:
        for _ in range(200):
            if deleted not in driver._last_activity:
                break
            await asyncio.sleep(0.05)
    finally:
        await services.stop()

    purged = {name for name, volume in volumes.items() if volume.remove.called}
    assert purged == {driver._get_volume_name(deleted)}
    assert live in driver._last_activity


async def test_a_session_known_only_by_its_shortened_label_is_live(managers: Any) -> None:
    app_manager, admin = managers
    store = PostgresSessionStore(app_manager)
    session_id = f"m{uuid.uuid4().hex}{uuid.uuid4().hex}"[:64]
    await _create(store, session_id)

    assert await live_sessions(admin, store, [session_id[:63], "nobody"]) == {session_id[:63]}


async def test_a_subagents_sandbox_lives_as_long_as_its_session(managers: Any) -> None:
    """Kept after its end, it holds the only copy of its work; without its session, nothing
    would ever delete it."""
    app_manager, admin = managers
    store = PostgresSessionStore(app_manager)
    short, long = f"s{uuid.uuid4().hex[:12]}", f"m_{uuid.uuid4().hex}{uuid.uuid4().hex}"[:64]
    for session_id in (short, long):
        await _create(store, session_id)
    children = [child_sandbox_id(session_id, "sub_00000001") for session_id in (short, long)]
    assert not children[1].endswith("sub_00000001"), "the long one had to be cut"

    assert await live_sessions(admin, store, children) == set(children)
    for session_id in (short, long):
        await store.delete_session(session_id, tenant_org_id=ORG)
    assert await live_sessions(admin, store, children) == set()


@pytest.mark.setting("sandboxes.snapshot_before_hibernate")
async def test_the_snapshot_an_organization_asks_for_is_taken_before_a_pause(
    managers: Any,
) -> None:
    app_manager, admin = managers
    store = PostgresSessionStore(app_manager)
    session_id = f"snap_{uuid.uuid4().hex[:8]}"
    await _create(store, session_id)
    token = current_tenant_org_id.set(ORG)
    try:
        await save_org_config(
            app_manager, ORG, "sandboxes", {"snapshot_before_hibernate": True}, []
        )
    finally:
        current_tenant_org_id.reset(token)
    hook = workspace_snapshots.before_pause_hook(FakeSandboxDriver(), store, app_manager, admin)

    await hook(session_id)

    record = await store.get_session(session_id, ORG)
    assert len(workspace_snapshots.snapshots_of(record)) == 1


async def test_a_connection_that_cannot_see_every_organization_purges_nothing(
    managers: Any,
) -> None:
    """Without ``ADMIN_DATABASE_URL`` (an installation allowed to start anyway), the lookup runs
    as the application role, which finds no session: that must not read as "deleted"."""
    app_manager, _ = managers
    limited = DatabaseSessionManager(os.environ["TEST_DATABASE_URL"], maintenance=True)
    try:
        with pytest.raises(MaintenanceAccessError):
            await live_sessions(limited, PostgresSessionStore(app_manager), ["whatever"])
    finally:
        await limited.close()
