"""A deleted session leaves nothing behind, whichever way it was deleted and whatever was down."""

from __future__ import annotations

import asyncio
import os
import pathlib
import time
import uuid
from collections.abc import AsyncIterator
from types import SimpleNamespace
from typing import Any

import pytest
from api.bootstrap.background import retention_policy_for
from api.db.models import OrganizationModel, SessionQueuedMessageModel, UserModel
from api.db.session import DatabaseSessionManager
from api.db.store import PostgresSessionStore
from api.services.attachments import AttachmentService
from api.services.audit import RetentionSweeper
from api.services.blob_store import BlobStoreError, DirectoryBlobStore
from api.services.purge_log import PurgeLog
from api.services.session_expiry import expire_sessions
from api.services.session_purge import purge_session, retry_purges
from api.services.settings import save_org_config
from api.services.workspace_snapshots import take_snapshot
from api.store import InMemorySessionStore
from sandbox_driver.exceptions import SandboxError
from sandbox_driver.fake_driver import FakeSandboxDriver
from sqlalchemy import text

from specifications.interfaces.sandbox import WorkspaceSnapshot, WorkspaceSpec
from specifications.interfaces.session import KEPT_SANDBOXES_KEY, SessionRecord
from tests.integration.test_ordinary_schema_owner import Database

DAY = 86_400
LATER = 40 * DAY


class _Cluster(FakeSandboxDriver):
    """A cluster that may refuse to delete anything."""

    down = False
    deletions = 0

    async def destroy_workspace(self, session_id: str) -> None:
        if self.down:
            raise SandboxError("the cluster does not answer")
        type(self).deletions += 1
        await super().destroy_workspace(session_id)

    async def delete_snapshot(self, snapshot: WorkspaceSnapshot) -> None:
        if self.down:
            raise SandboxError("the cluster does not answer")
        await super().delete_snapshot(snapshot)

    def holds(self) -> set[str]:
        return {*self._files, *self._snapshots}


class _Bucket(DirectoryBlobStore):
    down = False

    async def delete(self, key: str, written_before: float) -> bool:
        if self.down:
            raise BlobStoreError("the bucket is down")
        return await super().delete(key, written_before)


class _Installation:
    """One organization's sessions, in memory or on PostgreSQL."""

    def __init__(self, folder: pathlib.Path, admin: Any = None, app: Any = None) -> None:
        self.admin, self.app, self.folder = admin, app, folder
        self.org, self.other = (f"{name}_{uuid.uuid4().hex[:8]}" for name in ("org", "other"))
        self.cluster, self.bucket = _Cluster(), _Bucket(folder)
        self.store: Any = PostgresSessionStore(app) if app else InMemorySessionStore()
        self.state = SimpleNamespace(
            session_store=self.store, sandbox_driver=self.cluster, db_manager=app
        )

    async def session(self, name: str, *, org: str = "", idle_days: int = 90, **more: Any) -> str:
        org = org or self.org
        session_id = f"{name}_{org}"
        used = int(time.time()) - idle_days * DAY
        await self.store.create_session(
            SessionRecord(session_id, org, f"u_{org}", name, updated_at=used, **more)
        )
        await self.cluster.ensure_workspace(
            WorkspaceSpec(
                session_id=session_id, tenant_org_id=org, tenant_user_id="u", container_image="i"
            )
        )
        return session_id

    async def attach(self, session_id: str, org: str, content: str) -> pathlib.Path:
        record = await AttachmentService(self.app).store_content(
            session_id=session_id,
            org_id=org,
            name="notes.txt",
            mime="text/plain",
            content=content.encode(),
        )
        return self.folder / record.sha256 / record.name

    async def rows(self, statement: str, **values: Any) -> list[Any]:
        async with self.admin.session(tenant_org_id=self.org) as session:
            return list((await session.execute(text(statement), values)).scalars())

    async def insert(self, table: str, **row: Any) -> None:
        await Database("", "", self.admin).seed(table, **row)

    async def retry(self, later: int) -> int:
        return await retry_purges(
            self.state, self.admin, now=int(time.time()) + later, blobs=self.bucket
        )


@pytest.fixture(params=["memory", "postgres"])
async def installation(
    request: pytest.FixtureRequest, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[_Installation]:
    monkeypatch.setenv("MAJORDOME_ATTACHMENTS_DIR", str(tmp_path))
    if request.param == "memory":
        AttachmentService._memory.clear()
        PurgeLog._MEMORY.clear()
        yield _Installation(tmp_path)
        return
    app_url, admin_url = os.getenv("TEST_DATABASE_URL"), os.getenv("ADMIN_DATABASE_URL")
    if not app_url or not admin_url:
        pytest.skip("needs PostgreSQL")
    app = DatabaseSessionManager(app_url)
    admin = DatabaseSessionManager.for_maintenance(admin_url)
    made = _Installation(tmp_path, admin, app)
    async with admin.session() as session:
        for org in (made.org, made.other):
            session.add(OrganizationModel(id=org, name=org, slug=org))
        await session.flush()
        for org in (made.org, made.other):
            session.add(UserModel(id=f"u_{org}", org_id=org, email=f"{org}@x.test", name=org))
    yield made
    async with admin.session() as session:
        await session.execute(
            text("DELETE FROM organizations WHERE id = ANY(:o)"), {"o": [made.org, made.other]}
        )
    await app.close()
    await admin.close()


async def test_a_deletion_that_fails_is_finished_later(installation: _Installation) -> None:
    here = installation
    child = f"child_{here.org}"
    gone = await here.session("gone", metadata={KEPT_SANDBOXES_KEY: [child]})
    stays = await here.session("stays")
    theirs = await here.session("theirs", org=here.other)
    await here.cluster.ensure_workspace(
        WorkspaceSpec(
            session_id=child, tenant_org_id=here.org, tenant_user_id="u", container_image="i"
        )
    )
    record = await here.store.get_session(gone, here.org)
    await take_snapshot(here.cluster, here.store, here.app, record, "before")
    own = await here.attach(gone, here.org, "only here")
    shared = await here.attach(gone, here.org, "shared")
    assert await here.attach(theirs, here.other, "shared") == shared

    here.cluster.down = here.bucket.down = True
    record = await here.store.get_session(gone, here.org)
    assert await purge_session(here.state, record)
    assert await here.store.get_session(gone, here.org) is None, "gone for people at once"
    assert await here.retry(2 * 3600) == 0
    assert {gone, child} < here.cluster.holds() and own.exists()

    here.cluster.down = here.bucket.down = False
    assert await here.retry(2 * 3600 + 60) == 0, "tried again later, not at every round"
    assert await here.retry(LATER) == 1

    assert here.cluster.holds() == {stays, theirs}
    assert not own.exists() and shared.exists()
    assert await here.retry(2 * LATER) == 0, "nothing is left to do"


async def test_a_file_uploaded_while_its_bytes_wait_to_be_deleted_is_kept(
    installation: _Installation,
) -> None:
    here = installation
    gone, stays = await here.session("gone"), await here.session("stays")
    path = await here.attach(gone, here.org, "the same bytes")
    await purge_session(here.state, await here.store.get_session(gone, here.org))
    assert await here.retry(1200) == 0 and path.exists(), "a recent write may be another upload's"

    await here.attach(stays, here.org, "the same bytes")

    assert await here.retry(LATER) == 1 and path.exists()


async def test_a_conversation_begun_again_under_the_same_id_keeps_its_workspace(
    installation: _Installation,
) -> None:
    """A chat thread's session is named after the thread."""
    here = installation
    thread = await here.session("thread")
    here.cluster.down = True
    await purge_session(here.state, await here.store.get_session(thread, here.org))
    here.cluster.down = False
    await here.session("thread", idle_days=0)
    await here.cluster.start_sandbox(thread)

    assert await here.retry(LATER) == 1

    assert thread in here.cluster.holds()


async def test_only_sessions_at_rest_expire(installation: _Installation) -> None:
    here = installation
    owner = f"u_{here.org}"
    old = await here.session(
        "old",
        metadata={"shared_teams": [], "mission_team": None, "restricted": {"readers": [owner]}},
    )
    shared = {
        await here.session("organization", is_shared=True),
        await here.session("collaborators", metadata={"collaborators": ["ann"]}),
        await here.session("linked", metadata={"public_link": {"id": "l"}}),
        await here.session("team", metadata={"shared_teams": ["t1"]}),
        await here.session("team_run", metadata={"shared_teams": [], "mission_team": "t1"}),
        await here.session("reader", metadata={"restricted": {"readers": ["ann"]}}),
    }
    kept = {
        *shared,
        await here.session("recent", idle_days=5),
        await here.session("theirs", org=here.other),
        await here.session("working", is_processing=True),
        (terminal := await here.session("terminal")),
    }
    await here.cluster.start_sandbox(terminal)
    if here.admin is not None:
        now = int(time.time())
        await here.insert("missions", id=f"m_{here.org}", org_id=here.org)
        for table, status, more in (
            ("session_waits", "claimed", {}),
            ("session_queued_messages", "accepted", {}),
            ("turn_traces", "running", {}),
            ("turn_traces", "interrupted", {"ended_at": now}),
            ("subagent_runs", "queued", {}),
            ("mission_runs", "paused", {"mission_id": f"m_{here.org}"}),
        ):
            session_id = await here.session(f"{table}_{status}")
            kept.add(session_id)
            await here.insert(
                table, id=uuid.uuid4().hex, org_id=here.org, session_id=session_id,
                status=status, **more,
            )  # fmt: skip
    before = int(time.time()) - 30 * DAY

    assert await expire_sessions(here.state, here.org, before, include_shared=False) == 1
    assert here.cluster.holds() == kept and old not in kept
    assert await expire_sessions(here.state, here.org, before, include_shared=True) == len(shared)
    assert here.cluster.holds() == kept - shared


@pytest.mark.parametrize("installation", ["postgres"], indirect=True)
@pytest.mark.setting("governance.session_retention_days")
@pytest.mark.setting("governance.session_retention_includes_shared")
async def test_retention_deletes_the_workspace_files_and_counters_of_the_sessions_it_expires(
    installation: _Installation,
) -> None:
    here = installation
    expired = [await here.session(f"s{n}") for n in range(3)]
    thread = await here.session("thread", is_shared=True)
    file = await here.attach(expired[0], here.org, "customer data")
    now = int(time.time())
    await here.insert(
        "spend_limits",
        id=f"l_{here.org}",
        org_id=here.org,
        subject_kind="org",
        period="session",
        amount_usd=1,
    )
    for session_id in (expired[0], thread):
        await here.insert(
            "spend_counters", limit_id=f"l_{here.org}", org_id=here.org, window_start=0,
            subject_key=f"org|session:{session_id}", updated_at=now, spent_usd=1, reserved_usd=0,
        )  # fmt: skip

    async def expire(org_id: str, before: int, include_shared: bool) -> int:
        return await expire_sessions(here.state, org_id, before, include_shared=include_shared)

    # Two replicas sweep at the same time.
    sweepers = [
        RetentionSweeper(
            here.admin,
            policy_provider=lambda org_id: retention_policy_for(here.admin, org_id),
            blobs=here.bucket,
            expire_sessions=expire,
        )
        for _ in range(2)
    ]
    await save_org_config(here.app, here.org, "governance", {"session_retention_days": 30}, [])
    _Cluster.deletions = 0
    counts = await asyncio.gather(*(sweeper.sweep() for sweeper in sweepers))
    assert sum(count.get("sessions", 0) for count in counts) == 3 == _Cluster.deletions
    retried = await asyncio.gather(*(here.retry(LATER) for _ in range(2)))

    assert sum(retried) == 1 and not file.exists()
    assert here.cluster.holds() == {thread}
    counters = "SELECT subject_key FROM spend_counters WHERE org_id = :o"
    assert await here.rows(counters, o=here.org) == [f"org|session:{thread}"]

    await save_org_config(
        here.app, here.org, "governance",
        {"session_retention_days": 30, "session_retention_includes_shared": True}, [],
    )  # fmt: skip
    await sweepers[0].sweep()
    assert here.cluster.holds() == set()
    assert await here.rows("SELECT id FROM session_purges WHERE org_id = :o", o=here.org) == []


@pytest.mark.parametrize("installation", ["postgres"], indirect=True)
async def test_a_message_being_stored_keeps_the_session_it_is_for(
    installation: _Installation,
) -> None:
    here = installation
    session_id = await here.session("old")
    before = int(time.time()) - 30 * DAY
    async with here.app.session(tenant_org_id=here.org) as sending:
        sending.add(
            SessionQueuedMessageModel(
                id=uuid.uuid4().hex, session_id=session_id, org_id=here.org,
                content="still there?", delivery="queue", status="accepted",
            )
        )  # fmt: skip
        await sending.flush()
        expiring = asyncio.create_task(
            expire_sessions(here.state, here.org, before, include_shared=False)
        )
        await asyncio.sleep(0.3)
        assert not expiring.done(), "it waits for the message"

    assert await expiring == 0
    assert session_id in here.cluster.holds()
