"""Sharing a server more widely does not hand its owner's signed-in account to everyone."""

from __future__ import annotations

import time
from collections.abc import AsyncIterator, Iterator
from typing import Any

import pytest
from api.main import app
from api.services.mcp_turn import _mcp_servers_store
from config_engine.crypto import CredentialCipher
from httpx import ASGITransport, AsyncClient

ORG = "sharing_org"
OWNER = {"X-Tenant-Org-Id": ORG, "X-Tenant-User-Id": "admin_user", "X-User-Role": "admin"}
cipher = CredentialCipher()


@pytest.fixture(autouse=True)
def clean() -> Iterator[None]:
    _mcp_servers_store.clear()
    yield
    _mcp_servers_store.clear()


@pytest.fixture
async def api() -> AsyncIterator[AsyncClient]:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        yield client


def _form(scope: str, **extra: Any) -> dict[str, Any]:
    return {
        "name": "Mailbox",
        "transport": "http",
        "endpoint_or_command": "https://203.0.113.9/mcp",
        "scope": scope,
        "auth": {
            "auth_type": "oauth2",
            "oauth_authorization_url": "https://id.example.test/authorize",
            "oauth_token_url": "https://id.example.test/token",
            "oauth_client_id": "invented-client",
        },
        "tools": [{"name": "read_mail", "description": "Read mail"}],
        **extra,
    }


async def _signed_in(api: AsyncClient) -> str:
    """A personal server its owner has signed in to."""
    created = await api.post("/v1/mcp/servers", json=_form("user"), headers=OWNER)
    assert created.status_code == 200, created.text
    server_id = str(created.json()["id"])
    _mcp_servers_store[server_id]["encrypted_auth"].update(
        access_token_enc=cipher.encrypt("invented-access"),
        refresh_token_enc=cipher.encrypt("invented-refresh"),
        expires_at=time.time() + 3600,
    )
    return server_id


def _tokens(server_id: str) -> set[str]:
    return set(_mcp_servers_store[server_id]["encrypted_auth"]) & {
        "access_token_enc",
        "refresh_token_enc",
    }


async def test_the_move_is_announced_and_drops_the_account(api: AsyncClient) -> None:
    server_id = await _signed_in(api)
    move = {"kind": "mcp_server", "id": server_id, "scope": "org"}

    preview = (await api.post("/v1/ownership/preview", json=move, headers=OWNER)).json()

    assert preview["allowed"]
    assert "signed in with your own account" in preview["problems"][0]["detail"]
    shared = await api.post("/v1/mcp/servers", json=_form("org", id=server_id), headers=OWNER)
    assert shared.json()["status"] == "needs_sign_in" and _tokens(server_id) == set()


async def test_the_owner_may_keep_the_account_deliberately(api: AsyncClient) -> None:
    server_id = await _signed_in(api)

    body = _form("org", id=server_id, keep_account=True)
    shared = await api.post("/v1/mcp/servers", json=body, headers=OWNER)

    assert shared.json()["scope"] == "org"
    assert _tokens(server_id) == {"access_token_enc", "refresh_token_enc"}


async def test_saving_without_sharing_keeps_the_account(api: AsyncClient) -> None:
    server_id = await _signed_in(api)

    await api.post("/v1/mcp/servers", json=_form("user", id=server_id), headers=OWNER)

    assert _tokens(server_id) == {"access_token_enc", "refresh_token_enc"}


async def test_a_stored_key_that_moves_is_announced(api: AsyncClient) -> None:
    body = _form("user")
    body["auth"] = {"auth_type": "api_key", "api_key": "invented-key"}
    server_id = (await api.post("/v1/mcp/servers", json=body, headers=OWNER)).json()["id"]
    move = {"kind": "mcp_server", "id": server_id, "scope": "org"}

    preview = (await api.post("/v1/ownership/preview", json=move, headers=OWNER)).json()

    assert [p["breaks"] for p in preview["problems"]] == [False]
    assert "everyone who can use the server will act with them" in preview["problems"][0]["detail"]


async def test_taking_a_shared_server_back_keeps_its_account(api: AsyncClient) -> None:
    created = await api.post("/v1/mcp/servers", json=_form("org"), headers=OWNER)
    server_id = str(created.json()["id"])
    _mcp_servers_store[server_id]["encrypted_auth"].update(
        access_token_enc=cipher.encrypt("invented-access"),
        refresh_token_enc=cipher.encrypt("invented-refresh"),
    )
    move = {"kind": "mcp_server", "id": server_id, "scope": "user"}

    preview = (await api.post("/v1/ownership/preview", json=move, headers=OWNER)).json()
    saved = await api.post("/v1/mcp/servers", json=_form("user", id=server_id), headers=OWNER)

    assert preview["problems"] == []
    assert saved.json()["scope"] == "user" and saved.json()["status"] != "needs_sign_in"
    assert _tokens(server_id) == {"access_token_enc", "refresh_token_enc"}
