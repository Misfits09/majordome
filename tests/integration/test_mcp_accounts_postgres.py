"""On PostgreSQL, one account is renewed once across replicas and a tool review is kept."""

from __future__ import annotations

import asyncio
import contextlib
import os
import time
import uuid
from collections.abc import AsyncIterator
from typing import Any

import pytest
from api.db.models import (
    McpMemberTokenModel,
    McpServerEntityModel,
    OrganizationModel,
    UserModel,
)
from api.db.session import DatabaseSessionManager
from api.services import mcp_accounts, mcp_engine
from api.services.mcp_listing import listed_tool
from api.services.mcp_review import record_listing
from config_engine.crypto import CredentialCipher
from sqlalchemy import select

TEST_DB_URL = os.getenv("TEST_DATABASE_URL", "")
ADMIN_DB_URL = os.getenv("ADMIN_DATABASE_URL", "")

pytestmark = pytest.mark.skipif(
    not (TEST_DB_URL and ADMIN_DB_URL), reason="TEST/ADMIN_DATABASE_URL not configured"
)
cipher = CredentialCipher()


@pytest.fixture
async def dbs() -> AsyncIterator[tuple[DatabaseSessionManager, DatabaseSessionManager]]:
    app_db, admin_db = DatabaseSessionManager(TEST_DB_URL), DatabaseSessionManager(ADMIN_DB_URL)
    yield app_db, admin_db
    await app_db.close()
    await admin_db.close()


def _tokens() -> dict[str, Any]:
    return {
        "access_token_enc": cipher.encrypt("invented-access-1"),
        "refresh_token_enc": cipher.encrypt("invented-refresh-1"),
        "expires_at": time.time() + 5,
    }


async def _server(admin: DatabaseSessionManager, *, member_mode: bool) -> tuple[str, str, str]:
    tag = uuid.uuid4().hex[:8]
    org, user, server = f"org_{tag}", f"user_{tag}", f"mcp-{tag}"
    auth = {
        "oauth_token_url": "https://id.example.test/token",
        "oauth_client_id": "invented-client",
        **({"oauth_mode": "member"} if member_mode else _tokens()),
    }
    async with admin.session() as session:
        session.add(OrganizationModel(id=org, name=org, slug=org.replace("_", "-")))
        await session.flush()
        session.add(UserModel(id=user, org_id=org, email=f"{user}@x.test", name=user))
        session.add(
            McpServerEntityModel(
                id=server,
                org_id=org,
                scope="org",
                name="Tracker",
                transport="http",
                endpoint_or_command="https://mcp.example.test/mcp",
                encrypted_auth=auth,
                created_at=int(time.time()),
                updated_at=int(time.time()),
            )
        )
        await session.flush()
        if member_mode:
            session.add(
                McpMemberTokenModel(
                    server_id=server,
                    user_id=user,
                    org_id=org,
                    tokens=_tokens(),
                    updated_at=int(time.time()),
                )
            )
    return org, server, user


@pytest.mark.parametrize("member_mode", [False, True])
async def test_replicas_renewing_one_account_send_one_request(
    dbs: tuple[DatabaseSessionManager, DatabaseSessionManager],
    monkeypatch: pytest.MonkeyPatch,
    member_mode: bool,
) -> None:
    app_db, admin = dbs
    org, server, user = await _server(admin, member_mode=member_mode)
    requests: list[str] = []

    async def token_endpoint(_url: str, payload: dict[str, str]) -> dict[str, Any]:
        requests.append(payload["refresh_token"])
        await asyncio.sleep(0.2)
        return {
            "access_token": "invented-access-2",
            "refresh_token": "invented-refresh-2",
            "expires_in": 3600,
        }

    monkeypatch.setattr(mcp_engine, "_post_token_request", token_endpoint)
    # Replicas share no lock of their own: only the database's holds them apart.
    monkeypatch.setattr(mcp_accounts, "account_lock", lambda *_: contextlib.nullcontext())
    member = user if member_mode else None

    renewed = await asyncio.gather(
        *(mcp_accounts.renewed_account(app_db, {}, org, server, member) for _ in range(3))
    )

    assert requests == ["invented-refresh-1"]
    assert len({a["access_token_enc"] for a in renewed if a}) == 1 and all(renewed)


async def test_a_listing_is_noted_on_the_organizations_own_server_only(
    dbs: tuple[DatabaseSessionManager, DatabaseSessionManager],
) -> None:
    app_db, admin = dbs
    org, server, _ = await _server(admin, member_mode=False)
    tools = [listed_tool("echo", "Echo", None, {})]

    await record_listing(app_db, {}, "org_somebody_else", server, tools, complete=True)
    await record_listing(app_db, {}, org, server, tools, complete=True)
    changed = [listed_tool("echo", "Different", None, {})]
    await asyncio.gather(
        *(record_listing(app_db, {}, org, server, changed, complete=True) for _ in range(3))
    )

    async with app_db.session(tenant_org_id=org) as session:
        review = (
            await session.execute(
                select(McpServerEntityModel.tool_review).where(McpServerEntityModel.id == server)
            )
        ).scalar_one()
    assert review["pins"] == {"echo": [tools[0].fingerprint]}
    assert review["held"]["echo"]["description"] == "Different"
