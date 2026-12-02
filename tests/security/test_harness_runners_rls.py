"""harness_runners under PostgreSQL row-level security: another organization sees, revokes and
authenticates none of an organization's runners."""

from __future__ import annotations

import os
import time
import uuid

import pytest
from api.db.models import HarnessRunnerModel, OrganizationModel, UserModel
from api.db.session import DatabaseSessionManager
from api.services.harness.runners import (
    authenticate,
    create_runner,
    format_token,
    member_runners,
    parse_token,
    revoke_runner,
)
from sqlalchemy import select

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
