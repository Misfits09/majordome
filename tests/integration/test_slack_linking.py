"""Slack workspace binding and finding the member a Slack user is linked to."""

from __future__ import annotations

import os
import uuid
from collections.abc import AsyncIterator, Callable
from typing import Any

import pytest
from api.auth.session_manager import SESSION_COOKIE_NAME, create_session_token
from api.db.models import OrganizationModel, UserModel
from api.db.session import DatabaseSessionManager
from api.main import app
from api.services.slack_link import (
    bind_workspace,
    find_member,
    link_member,
    member_may_write,
    reset_memory_workspaces,
    unbind_workspace,
    workspace_org,
)
from fastapi.testclient import TestClient

ADMIN_URL = os.getenv("ADMIN_DATABASE_URL", "")


@pytest.mark.asyncio
async def test_workspace_binding_without_a_database() -> None:
    reset_memory_workspaces()
    assert await workspace_org(None, "T1") is None
    await bind_workspace(None, "T1", "org_a", "admin")
    assert await workspace_org(None, "T1") == "org_a"
    with pytest.raises(ValueError, match="another organization"):
        await bind_workspace(None, "T1", "org_b", "mallory")
    assert not await unbind_workspace(None, "T1", "org_b")
    assert await unbind_workspace(None, "T1", "org_a")
    assert await workspace_org(None, "T1") is None


def _client(user: str, org: str, roles: list[str]) -> TestClient:
    client = TestClient(app)
    client.cookies.set(
        SESSION_COOKIE_NAME, create_session_token(user_id=user, org_id=org, roles=roles)
    )
    return client


def test_admin_binds_the_connected_workspace_to_their_org(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("DEV_AUTH_BYPASS", raising=False)
    monkeypatch.delenv("MAJORDOME_TRUST_PROXY_HEADERS", raising=False)
    reset_memory_workspaces()

    class _Bot:
        team_id = "T_ACME"

    class _Bots:
        async def list(self, org_id: str) -> list[_Bot]:
            return [_Bot()]

    monkeypatch.setattr(app.state, "slack_bot_store", _Bots(), raising=False)
    admin = _client("boss", "org_a", ["admin", "developer"])
    member = _client("dev", "org_a", ["developer"])

    assert member.put("/v1/admin/slack/workspace").status_code == 403
    bound = admin.put("/v1/admin/slack/workspace").json()
    assert bound == {
        "connected_team_id": "T_ACME",
        "bound_org_id": "org_a",
        "bound_to_this_org": True,
    }

    rival = _client("evil", "org_b", ["admin", "developer"])
    conflict = rival.put("/v1/admin/slack/workspace")
    assert conflict.status_code == 409
    assert admin.delete("/v1/admin/slack/workspace").json()["bound_org_id"] is None


@pytest.fixture
async def admin_manager(require_database: Callable[[Exception, str], None]) -> AsyncIterator[Any]:
    if not ADMIN_URL:
        pytest.skip("ADMIN_DATABASE_URL not configured")
    manager = DatabaseSessionManager(ADMIN_URL)
    try:
        await manager.create_tables()
    except Exception as err:
        require_database(err, ADMIN_URL)
    yield manager
    await manager.close()


@pytest.mark.asyncio
async def test_member_lookup_is_scoped_to_the_workspace_org(admin_manager: Any) -> None:
    tag = uuid.uuid4().hex[:8]
    org_a, org_b = f"sl_org_a_{tag}", f"sl_org_b_{tag}"
    async with admin_manager.session() as session:
        for org in (org_a, org_b):
            session.add(OrganizationModel(id=org, name=org, slug=org.replace("_", "-")))
        await session.flush()
        session.add(
            UserModel(id=f"alice_{tag}", org_id=org_a, email=f"alice_{tag}@acme.io", name="Alice")
        )
        session.add(
            UserModel(id=f"bob_{tag}", org_id=org_b, email=f"alice_{tag}@other.io", name="Bob")
        )

    # Nothing is linked yet, and an e-mail match never crosses organizations.
    assert await find_member(admin_manager, "U1", org_a) is None
    assert await find_member(admin_manager, "U1", org_a, f"alice_{tag}@other.io") is None
    assert await find_member(admin_manager, "U1", org_a, f"alice_{tag}@acme.io") == (
        f"alice_{tag}",
        org_a,
    )

    # A confirmed link is found by Slack id - but only inside the member's own org.
    assert await link_member(admin_manager, f"alice_{tag}", org_a, "U1")
    assert await find_member(admin_manager, "U1", org_a) == (f"alice_{tag}", org_a)
    assert await find_member(admin_manager, "U1", org_b) is None
    # Linking into a different org's member fails.
    assert not await link_member(admin_manager, f"alice_{tag}", org_b, "U9")


@pytest.mark.asyncio
async def test_the_connected_account_wins_over_an_address_and_reads_no_other_member(
    admin_manager: Any,
) -> None:
    tag = uuid.uuid4().hex[:8]
    org = f"sl_org_{tag}"
    async with admin_manager.session() as session:
        session.add(OrganizationModel(id=org, name=org, slug=org.replace("_", "-")))
        await session.flush()
        for name, slack in (("a", None), ("b", f"U{tag}")):
            session.add(
                UserModel(
                    id=f"{name}_{tag}",
                    org_id=org,
                    email=f"{name.upper()}_{tag}@Acme.io",
                    name=name,
                    settings={"slack_user_id": slack} if slack else {},
                )
            )

    assert await find_member(admin_manager, f"U{tag}", org, f"a_{tag}@acme.io") == (
        f"b_{tag}",
        org,
    )
    assert await find_member(admin_manager, "U_other", org, f"a_{tag}@acme.io") == (
        f"a_{tag}",
        org,
    )


@pytest.mark.asyncio
async def test_only_a_role_that_may_change_something_lets_a_member_publish(
    admin_manager: Any,
) -> None:
    tag = uuid.uuid4().hex[:8]
    org = f"sl_org_{tag}"
    async with admin_manager.session() as session:
        session.add(OrganizationModel(id=org, name=org, slug=org.replace("_", "-")))
        await session.flush()
        for name, role in (("dev", "member"), ("watcher", "viewer")):
            session.add(
                UserModel(
                    id=f"{name}_{tag}",
                    org_id=org,
                    email=f"{name}_{tag}@acme.io",
                    name=name,
                    role=role,
                )
            )

    assert await member_may_write(admin_manager, org, f"dev_{tag}")
    assert not await member_may_write(admin_manager, org, f"watcher_{tag}")
    assert not await member_may_write(admin_manager, org, f"nobody_{tag}")
