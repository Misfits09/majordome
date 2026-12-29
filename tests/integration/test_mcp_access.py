"""Who may run another server: only those who see it, and only if they may write."""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterator
from typing import Any

import pytest
from api.main import app
from api.routers import mcp_servers
from api.services import mcp_turn
from httpx import ASGITransport, AsyncClient

ORG = "access_org"
ADMIN = {"X-Tenant-Org-Id": ORG, "X-Tenant-User-Id": "admin_user", "X-User-Role": "admin"}
ALICE = {"X-Tenant-Org-Id": ORG, "X-Tenant-User-Id": "alice", "X-User-Role": "developer"}
BOB = {"X-Tenant-Org-Id": ORG, "X-Tenant-User-Id": "bob", "X-User-Role": "developer"}
VIEWER = {"X-Tenant-Org-Id": ORG, "X-Tenant-User-Id": "carol", "X-User-Role": "viewer"}


@pytest.fixture
def probed(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The addresses the platform connected to."""
    seen: list[str] = []

    async def probe(**kwargs: Any) -> tuple[str, list[dict[str, Any]], None]:
        seen.append(kwargs["endpoint_or_command"])
        return "connected", [], None

    monkeypatch.setattr(mcp_servers, "probe_and_fetch_tools", probe)
    return seen


@pytest.fixture(autouse=True)
def stores(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setattr(app.state, "mcp_member_tokens", None, raising=False)
    mcp_turn._mcp_servers_store.clear()
    yield
    mcp_turn._mcp_servers_store.clear()


@pytest.fixture
async def api() -> AsyncIterator[AsyncClient]:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        yield client


def _server(**changes: Any) -> dict[str, Any]:
    return {
        "name": "Mine",
        "transport": "http",
        "endpoint_or_command": "https://kb.example.test/mcp",
        "scope": "user",
        "tools": [{"name": "echo", "description": "Echo"}],
        "auth": {"auth_type": "api_key", "api_key": "invented-key-for-tests"},
        **changes,
    }


async def test_only_who_sees_a_server_and_may_write_can_probe_it(
    api: AsyncClient, probed: list[str]
) -> None:
    created = await api.post("/v1/mcp/servers", json=_server(), headers=ALICE)
    assert created.status_code == 200, created.text
    path = f"/v1/mcp/servers/{created.json()['id']}/probe"

    for other in (BOB, ADMIN):
        refused = await api.post(path, headers=other)
        assert refused.status_code == 404
    assert probed == []

    assert (await api.post(path, headers=ALICE)).status_code == 200
    assert len(probed) == 1

    shared = await api.post("/v1/mcp/servers", json=_server(scope="org"), headers=ADMIN)
    refused = await api.post(f"/v1/mcp/servers/{shared.json()['id']}/probe", headers=VIEWER)
    assert refused.status_code == 403
    assert len(probed) == 1
