"""Replicas that start together on an empty database all start."""

from __future__ import annotations

import asyncio
import os
import uuid

import pytest
from api.bootstrap import persistence
from api.db.models import OrganizationModel, UserModel
from api.db.session import DatabaseSessionManager

ADMIN_DATABASE_URL = os.getenv("ADMIN_DATABASE_URL", "")
pytestmark = pytest.mark.skipif(not ADMIN_DATABASE_URL, reason="needs PostgreSQL")


async def test_replicas_seed_the_default_organization_together(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One of two used to crash on the other's row, and only started once restarted."""
    org, user = f"org_seed_{uuid.uuid4().hex[:8]}", f"dev_{uuid.uuid4().hex[:8]}"
    monkeypatch.setattr(persistence, "DEFAULT_ORG_ID", org)
    monkeypatch.setattr(persistence, "DEV_USER_ID", user)
    monkeypatch.setattr(persistence, "dev_identity_enabled", lambda: False)
    replicas = [DatabaseSessionManager(ADMIN_DATABASE_URL) for _ in range(6)]
    try:
        await asyncio.gather(*(persistence._seed_default_identity(r) for r in replicas))
        async with replicas[0].session() as session:
            assert await session.get(OrganizationModel, org) is not None
            assert await session.get(UserModel, user) is None, "no dev identity when it is off"
    finally:
        await asyncio.gather(*(r.close() for r in replicas))
