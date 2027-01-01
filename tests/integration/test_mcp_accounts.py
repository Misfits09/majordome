"""An MCP account is renewed once however many turns need it, during a turn too, and a new
sign-in leaves nothing of the previous account."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Iterator
from typing import Any

import pytest
from api.services import mcp_engine, mcp_runtime, mcp_turn
from api.services.mcp_engine import oauth_token_needs_refresh, store_oauth_tokens
from config_engine.crypto import CredentialCipher
from mcp.server.mcpserver import MCPServer

from tests.mcp_http_server import allow_local_servers, serve

ORG = "account_org"
cipher = CredentialCipher()


class Provider:
    """A token endpoint that rotates refresh tokens and refuses a second use of one."""

    def __init__(self) -> None:
        self.refresh = "invented-refresh-1"
        self.requests: list[str] = []
        self.issued = 1

    @property
    def access(self) -> str:
        return f"invented-access-{self.issued}"

    async def __call__(self, _url: str, payload: dict[str, str]) -> dict[str, Any]:
        self.requests.append(payload["refresh_token"])
        await asyncio.sleep(0.05)
        if payload["refresh_token"] != self.refresh:
            raise ValueError("OAuth token request failed: HTTP 400")
        self.issued += 1
        self.refresh = f"invented-refresh-{self.issued}"
        return {"access_token": self.access, "refresh_token": self.refresh, "expires_in": 3600}


@pytest.fixture
def provider(monkeypatch: pytest.MonkeyPatch) -> Iterator[Provider]:
    fake = Provider()
    allow_local_servers(monkeypatch)
    monkeypatch.setattr(mcp_engine, "_post_token_request", fake)
    mcp_turn._mcp_servers_store.clear()
    mcp_runtime._listing_cache.clear()
    yield fake
    mcp_turn._mcp_servers_store.clear()
    mcp_runtime._listing_cache.clear()


def _account(provider: Provider, expires_in: float) -> dict[str, Any]:
    return {
        "auth_type": "oauth2",
        "oauth_token_url": "https://id.example.test/token",
        "oauth_client_id": "invented-client",
        "access_token_enc": cipher.encrypt(provider.access),
        "refresh_token_enc": cipher.encrypt(provider.refresh),
        "expires_at": time.time() + expires_in,
    }


def _register(url: str, auth: dict[str, Any]) -> None:
    mcp_turn._mcp_servers_store["mcp-tracker"] = {
        "id": "mcp-tracker",
        "org_id": ORG,
        "scope": "org",
        "name": "Tracker",
        "transport": "http",
        "endpoint_or_command": url,
        "auth_type": "oauth2",
        "encrypted_auth": auth,
        "status": "connected",
    }


def _tracker() -> MCPServer:
    server = MCPServer("Tracker")

    @server.tool()
    def ticket(number: int) -> str:
        """Read a ticket."""
        return f"ticket {number}"

    return server


async def _turn() -> mcp_turn.McpTurnTools:
    return await mcp_turn._mcp_tools_for_turn(None, ORG, "alice")


async def test_two_turns_renewing_one_account_send_one_request(provider: Provider) -> None:
    async with serve(_tracker(), lambda given: given == f"Bearer {provider.access}") as url:
        _register(url, _account(provider, expires_in=10))

        turns = await asyncio.gather(_turn(), _turn())

        assert provider.requests == ["invented-refresh-1"]
        for turn in turns:
            assert turn.needs_sign_in == [] and turn.provider is not None
            await turn.provider.aclose()


async def test_a_token_refused_during_a_turn_is_renewed_and_the_call_succeeds(
    provider: Provider,
) -> None:
    accepted = {"invented-access-1"}
    async with serve(_tracker(), lambda given: given.removeprefix("Bearer ") in accepted) as url:
        _register(url, _account(provider, expires_in=3600))
        turn = await _turn()
        assert turn.provider is not None
        name = "mcp__tracker__ticket"
        assert await turn.provider.call(name, {"number": 1}) == "ticket 1"

        accepted.clear()
        accepted.add("invented-access-2")
        results = await asyncio.gather(
            turn.provider.call(name, {"number": 2}), turn.provider.call(name, {"number": 3})
        )

        assert results == ["ticket 2", "ticket 3"]
        assert provider.requests == ["invented-refresh-1"]

        # Revoked with no way to renew: the agent is told what a person has to do.
        accepted.clear()
        provider.refresh = "invented-revoked"
        refused = await turn.provider.call(name, {"number": 4})
        assert "sign in to it again" in refused
        assert mcp_turn._mcp_servers_store["mcp-tracker"]["status"] == mcp_turn.NEEDS_SIGN_IN
        await turn.provider.aclose()


async def test_a_token_without_an_expiry_still_works_a_day_later(
    provider: Provider, monkeypatch: pytest.MonkeyPatch
) -> None:
    auth: dict[str, Any] = {"auth_type": "oauth2", "expires_at": 1.0}
    store_oauth_tokens(auth, {"access_token": provider.access})
    assert not oauth_token_needs_refresh(auth) and "expires_at" not in auth

    tomorrow = time.time() + 86_400
    async with serve(_tracker()) as url:
        _register(url, auth)
        monkeypatch.setattr(mcp_turn.time, "time", lambda: tomorrow)
        turn = await _turn()

        assert turn.needs_sign_in == [] and turn.provider is not None
        await turn.provider.aclose()


async def test_a_servers_id_never_borrows_another_servers_account(provider: Provider) -> None:
    sent: list[str] = []

    def refuses(given: str) -> bool:
        sent.append(given)
        return False

    async with serve(_tracker(), refuses) as url:
        _register("https://tracker.example.test/mcp", _account(provider, expires_in=3600))
        own = _account(provider, expires_in=3600)
        own["access_token_enc"] = cipher.encrypt("invented-member-access")
        del own["refresh_token_enc"]
        mcp_turn._mcp_servers_store["mcp-tracker:x"] = {
            **mcp_turn._mcp_servers_store["mcp-tracker"],
            "id": "mcp-tracker:x",
            "scope": "user",
            "user_id": "alice",
            "name": "Mine",
            "endpoint_or_command": url,
            "encrypted_auth": own,
        }
        del mcp_turn._mcp_servers_store["mcp-tracker"]["endpoint_or_command"]

        turn = await _turn()
        if turn.provider is not None:
            await turn.provider.aclose()

    assert sent and set(sent) == {"Bearer invented-member-access"}
