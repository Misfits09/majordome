"""What each role may do: a read-only member changes nothing, and only owners and administrators
change what is theirs to decide or see what each person spends."""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock

import pytest
from api.main import app
from fastapi.testclient import TestClient

from tests.support.real_app import Tenant, client, tenant

__all__ = ["client", "tenant"]

TOKEN = "invented-forge-token-0000000000"


@pytest.mark.parametrize("forge", ["gitlab", "bitbucket"])
def test_a_viewer_neither_saves_nor_removes_a_forge_token(
    client: TestClient, tenant: Tenant, monkeypatch: pytest.MonkeyPatch, forge: str
) -> None:
    whoami = AsyncMock(return_value="octo")
    monkeypatch.setattr(app.state.git_engine.forges[forge], "whoami", whoami)
    base = f"/v1/user/credentials/{forge}"
    body = {"token": TOKEN, "email": "octo@example.com"}
    assert client.put(base, json=body, headers=tenant.owner).status_code == 200

    assert client.put(base, json=body, headers=tenant.demoted).status_code == 403
    assert client.delete(base, headers=tenant.demoted).status_code == 403

    assert whoami.await_count == 1
    assert client.get(base, headers=tenant.owner).json()["linked"] is True
    client.delete(base, headers=tenant.owner)


@pytest.mark.parametrize(
    ("method", "path", "body"),
    [
        ("DELETE", "/v1/user/git-signing", None),
        ("DELETE", "/v1/slack/connection", None),
        ("DELETE", "/v1/chat/accounts/discord", None),
        ("DELETE", "/v1/user/credentials/cred_any", None),
        ("PUT", "/v1/mcp/servers/any/env", {"values": {}}),
        ("POST", "/v1/mcp/servers/any/oauth/authorize", None),
    ],
)
def test_a_viewer_is_refused_on_every_other_credential_route(
    client: TestClient, tenant: Tenant, method: str, path: str, body: dict[str, Any] | None
) -> None:
    refused = client.request(method, path, json=body, headers=tenant.demoted)

    assert refused.status_code == 403, refused.text


def test_a_viewer_neither_resets_their_sessions_nor_gets_a_new_one(
    client: TestClient, tenant: Tenant
) -> None:
    session_id = tenant.session(client)
    before = client.get("/v1/sessions", headers=tenant.owner).json()

    refused = client.post("/v1/sessions/reset", headers=tenant.demoted)

    assert refused.status_code == 403, refused.text
    after = client.get("/v1/sessions", headers=tenant.owner).json()
    assert after == before and session_id in str(after)


def test_only_the_owner_clears_the_supervision_mode_of_a_session(
    client: TestClient, tenant: Tenant
) -> None:
    collaborator = tenant.colleague
    session_id = tenant.session(
        client, permission_mode="ask", collaborators=[tenant.user("colleague")]
    )
    url = f"/v1/sessions/{session_id}"

    def stored() -> dict[str, Any]:
        metadata: dict[str, Any] = client.get(url, headers=tenant.owner).json()["metadata"]
        return metadata

    for value in (None, "auto", ""):
        refused = client.patch(
            url, json={"metadata": {"permission_mode": value}}, headers=collaborator
        )
        assert refused.status_code in (403, 422), refused.text
        assert stored()["permission_mode"] == "ask"
    # What supervises nothing stays theirs to change.
    model = {"metadata": {"selected_model": "openai/gpt-test"}}
    assert client.patch(url, json=model, headers=collaborator).status_code == 200
    assert stored()["permission_mode"] == "ask"

    cleared = client.patch(url, json={"metadata": {"permission_mode": None}}, headers=tenant.owner)

    assert cleared.status_code == 200, cleared.text
    assert "permission_mode" not in stored()
    assert stored()["selected_model"] == "openai/gpt-test"


@pytest.mark.parametrize("who", ["viewer", "colleague"])
def test_only_administrators_see_what_each_member_and_key_spent(
    client: TestClient, tenant: Tenant, who: str
) -> None:
    headers = tenant.viewer if who == "viewer" else tenant.colleague

    seen = client.get("/v1/settings/org/usage", headers=headers)
    administrators = client.get("/v1/settings/org/usage", headers=tenant.admin).json()

    assert seen.status_code == 200, seen.text
    assert {"by_member", "by_credential"}.isdisjoint(seen.json())
    assert {"total_cost_usd", "by_agent"} <= set(seen.json())
    assert {"by_member", "by_credential"} <= set(administrators)
