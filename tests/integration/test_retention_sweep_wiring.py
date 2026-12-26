"""The background retention sweep deletes what an organization's governance windows expire."""

from __future__ import annotations

import os
import pathlib
import time
import uuid
from collections.abc import AsyncIterator, Callable
from typing import Any

import pytest
from api.bootstrap.background import retention_policy_for
from api.db.models import OrganizationModel, SessionModel, UserModel
from api.db.session import DatabaseSessionManager
from api.services.attachments import AttachmentRecord, AttachmentService
from api.services.audit import AuditService, RetentionSweeper
from api.services.blob_store import BlobStoreError, DirectoryBlobStore
from api.services.settings import save_org_config
from sqlalchemy import text

DAY = 86400


@pytest.fixture
async def managers(
    require_database: Callable[[Exception, str], None],
) -> AsyncIterator[tuple[DatabaseSessionManager, DatabaseSessionManager]]:
    app_url, admin_url = os.getenv("TEST_DATABASE_URL"), os.getenv("ADMIN_DATABASE_URL")
    if not app_url or not admin_url:
        pytest.skip("TEST_DATABASE_URL and ADMIN_DATABASE_URL are required")
    app, admin = DatabaseSessionManager(app_url), DatabaseSessionManager(admin_url)
    try:
        async with admin.session() as session:
            await session.execute(text("SELECT 1"))
    except Exception as err:
        require_database(err, admin_url)
    yield app, admin
    await app.close()
    await admin.close()


@pytest.mark.setting("governance.audit_retention_days")
async def test_the_sweep_deletes_expired_rows_for_organizations_that_set_a_window(
    managers: tuple[DatabaseSessionManager, DatabaseSessionManager],
) -> None:
    app, admin = managers
    now = int(time.time())
    kept_forever, windowed = f"keep_{uuid.uuid4().hex[:8]}", f"win_{uuid.uuid4().hex[:8]}"
    async with admin.session() as session:
        for org in (kept_forever, windowed):
            session.add(OrganizationModel(id=org, name=org, slug=org))
    try:
        await save_org_config(app, windowed, "governance", {"audit_retention_days": 30}, [])
        for org in (kept_forever, windowed):
            audit = AuditService(app)
            await audit.record("tool_call", org_id=org, tool_name="old", now=now - 90 * DAY)
            await audit.record("tool_call", org_id=org, tool_name="recent", now=now - DAY)

        sweeper = RetentionSweeper(
            admin, policy_provider=lambda org_id: retention_policy_for(admin, org_id)
        )
        counts = await sweeper.sweep(now=now)

        async def remaining(org: str) -> list[Any]:
            async with admin.session() as session:
                rows = await session.execute(
                    text("SELECT tool_name FROM audit_events WHERE org_id = :o ORDER BY tool_name"),
                    {"o": org},
                )
                return [row[0] for row in rows]

        assert counts.get("audit_events", 0) >= 1
        assert await remaining(windowed) == ["recent"]
        assert await remaining(kept_forever) == ["old", "recent"], "no window means keep forever"
    finally:
        async with admin.session() as session:
            for org in (kept_forever, windowed):
                for table in ("audit_events", "org_settings"):
                    await session.execute(
                        text(f"DELETE FROM {table} WHERE org_id = :o"), {"o": org}
                    )
                await session.execute(text("DELETE FROM organizations WHERE id = :o"), {"o": org})


class _Bytes(DirectoryBlobStore):
    """A folder that may refuse to delete, as a bucket does while it is down."""

    down = False

    async def delete(self, key: str, written_before: float) -> bool:
        if self.down:
            raise BlobStoreError("the bucket is down")
        return await super().delete(key, written_before)


@pytest.mark.setting("governance.attachment_retention_days")
@pytest.mark.setting("governance.session_retention_days")
async def test_the_sweep_deletes_the_bytes_that_only_expired_uploads_name(
    managers: tuple[DatabaseSessionManager, DatabaseSessionManager],
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app, admin = managers
    monkeypatch.setenv("MAJORDOME_ATTACHMENTS_DIR", str(tmp_path))
    now = int(time.time())
    windowed, other = f"win_{uuid.uuid4().hex[:8]}", f"other_{uuid.uuid4().hex[:8]}"
    active, idle, theirs = (f"{name}_{windowed}" for name in ("active", "idle", "theirs"))
    async with admin.session() as session:
        for org in (windowed, other):
            session.add(OrganizationModel(id=org, name=org, slug=org))
        await session.flush()
        for org in (windowed, other):
            session.add(UserModel(id=f"u_{org}", org_id=org, email=f"{org}@x.test", name=org))
        await session.flush()
        for id_, org, used in ((active, windowed, 1), (idle, windowed, 90), (theirs, other, 1)):
            session.add(
                SessionModel(
                    id=id_,
                    org_id=org,
                    user_id=f"u_{org}",
                    title=id_,
                    created_at=now - 90 * DAY,
                    updated_at=now - used * DAY,
                )
            )
    service = AttachmentService(app)

    async def attach(name: str, session_id: str, *, days: int, written: int = 90) -> pathlib.Path:
        record: AttachmentRecord = await service.store_content(
            session_id=session_id,
            org_id=other if session_id == theirs else windowed,
            name=f"{name}.log",
            mime="text/plain",
            content=f"{name} {windowed}".encode(),
        )
        async with admin.session() as session:
            await session.execute(
                text("UPDATE attachments SET created_at = :t WHERE id = :i"),
                {"t": now - days * DAY, "i": record.id},
            )
        path = tmp_path / record.sha256 / record.name
        os.utime(path, (now - written * DAY, now - written * DAY))
        return path

    async def rows(org: str) -> list[str]:
        async with admin.session() as session:
            found = await session.execute(
                text("SELECT name FROM attachments WHERE org_id = :o ORDER BY name"), {"o": org}
            )
            return [row[0] for row in found]

    try:
        await save_org_config(
            app,
            windowed,
            "governance",
            {"attachment_retention_days": 30, "session_retention_days": 60},
            [],
        )
        old = await attach("old", active, days=90)
        await attach("shared", active, days=90)
        shared = await attach("shared", theirs, days=90)
        recent = await attach("recent", active, days=1)
        again = await attach("uploaded_again", active, days=90, written=0)
        in_idle_session = await attach("in_idle_session", idle, days=20)
        blobs = _Bytes(tmp_path)
        sweeper = RetentionSweeper(
            admin,
            policy_provider=lambda org_id: retention_policy_for(admin, org_id),
            blobs=blobs,
        )

        blobs.down = True
        await sweeper.sweep(now=now)
        assert {"old.log", "in_idle_session.log"} <= set(await rows(windowed)), "to try again"

        blobs.down = False
        await sweeper.sweep(now=now)
        assert not old.exists() and not in_idle_session.exists()
        assert shared.exists() and recent.exists() and again.exists()
        assert "old.log" not in await rows(windowed) and "recent.log" in await rows(windowed)
        assert await rows(other) == ["shared.log"], "no window means keep forever"
    finally:
        async with admin.session() as session:
            for org in (windowed, other):
                for table in ("attachments", "sessions", "users", "audit_events", "org_settings"):
                    await session.execute(
                        text(f"DELETE FROM {table} WHERE org_id = :o"), {"o": org}
                    )
                await session.execute(text("DELETE FROM organizations WHERE id = :o"), {"o": org})
