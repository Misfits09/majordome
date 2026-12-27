"""harness_runners under PostgreSQL row-level security: another organization sees, revokes and
authenticates none of an organization's runners."""

from __future__ import annotations

import os
import time
import uuid
from types import SimpleNamespace

import pytest
from api.db.models import HarnessRunnerModel, OrganizationModel, UserModel
from api.db.session import DatabaseSessionManager
from api.db.store import PostgresSessionStore
from api.routers.harness import _forget_deleted
from api.services.harness.runners import (
    authenticate,
    create_runner,
    format_token,
    member_runners,
    parse_token,
    record_presence,
    revoke_runner,
)
from sqlalchemy import select

from specifications.interfaces.session import SessionRecord

TEST_DATABASE_URL = os.getenv("TEST_DATABASE_URL")

pytestmark = pytest.mark.skipif(
    not TEST_DATABASE_URL, reason="Requires disposable test PostgreSQL with RLS"
)


async def _org_with_member(db: DatabaseSessionManager) -> tuple[str, str]:
    org = f"org_{uuid.uuid4().hex[:12]}"
    user = f"u_{org}"
    now = int(time.time())
    async with db.session(tenant_org_id=org) as s:
        s.add(OrganizationModel(id=org, name=org, slug=org, created_at=now))
        await s.flush()
        s.add(UserModel(id=user, org_id=org, email=f"{user}@t.com", name="A", created_at=now))
    return org, user


@pytest.mark.asyncio
async def test_runners_are_isolated_between_organizations() -> None:
    assert TEST_DATABASE_URL is not None
    db = DatabaseSessionManager(TEST_DATABASE_URL)
    org_a, alice = await _org_with_member(db)
    org_b, _ = await _org_with_member(db)
    runner, token = await create_runner(db, org_a, alice, "laptop")

    assert await member_runners(db, org_b, alice) == []
    assert await revoke_runner(db, org_b, alice, runner.id) is False
    parsed = parse_token(token)
    assert parsed is not None
    # The same runner id and secret presented as another organization's token: refused.
    assert await authenticate(db, format_token(org_b, parsed.runner_id, parsed.secret)) is None
    async with db.session(tenant_org_id=org_b) as s:
        # RLS, not a WHERE clause: an unfiltered read as B sees none of A's runners.
        assert (await s.execute(select(HarnessRunnerModel))).scalars().all() == []

    found = await authenticate(db, token)
    assert found is not None and found.id == runner.id and found.org_id == org_a
    assert [r.id for r in await member_runners(db, org_a, alice)] == [runner.id]
    assert await revoke_runner(db, org_a, alice, runner.id) is True
    assert await authenticate(db, token) is None
    await db.close()


@pytest.mark.asyncio
async def test_a_replica_leaving_does_not_take_a_runner_offline_that_moved() -> None:
    assert TEST_DATABASE_URL is not None
    db = DatabaseSessionManager(TEST_DATABASE_URL)
    org, user = await _org_with_member(db)
    runner, _ = await create_runner(db, org, user, "laptop")
    await record_presence(db, org, runner.id, replica="replica-b")

    await record_presence(db, org, runner.id, replica="", leaving="replica-a")
    assert [r.connected_replica for r in await member_runners(db, org, user)] == ["replica-b"]
    await record_presence(db, org, runner.id, replica="", leaving="replica-b")
    assert [r.online for r in await member_runners(db, org, user)] == [False]
    await db.close()


@pytest.mark.asyncio
async def test_a_runner_is_told_to_forget_only_the_sessions_its_organization_deleted() -> None:
    """Read under row-level security: a session the query cannot see would be removed from the
    member's machine."""
    assert TEST_DATABASE_URL is not None
    db = DatabaseSessionManager(TEST_DATABASE_URL)
    org, user = await _org_with_member(db)
    other, _ = await _org_with_member(db)
    store = PostgresSessionStore(db)
    held = f"session_{uuid.uuid4().hex[:8]}"
    await store.create_session(
        SessionRecord(session_id=held, tenant_org_id=org, tenant_user_id=user, title="t")
    )
    told: list[dict[str, object]] = []

    class _Connection:
        org_id = org

        async def control(self, message: dict[str, object]) -> None:
            told.append(message)

    state = SimpleNamespace(session_store=store)
    await _forget_deleted(state, _Connection(), [held, "session_deleted"])  # type: ignore[arg-type]
    assert told == [{"op": "forget", "sessions": ["session_deleted"]}]

    _Connection.org_id = other
    await _forget_deleted(state, _Connection(), [held])  # type: ignore[arg-type]
    assert told[-1] == {"op": "forget", "sessions": [held]}
    await db.close()
