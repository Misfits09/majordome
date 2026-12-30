"""A member's forge accounts, and the sandbox's way to their repositories, through the application
as it starts."""

from __future__ import annotations

from unittest.mock import AsyncMock

import httpx
import pytest
from api.auth import git_gateway_token
from api.main import app
from api.routers import github_credentials
from api.services.git_gateway_env import CAPABILITY_HEADER
from api.services.opened_repositories import OPENED_REPOSITORIES_KEY, opened_entries
from fastapi.testclient import TestClient

from specifications.interfaces.session import SessionRecord
from tests.support.real_app import Tenant, anonymous_is_refused, client, stubbed_client, tenant

__all__ = ["client", "tenant"]

TOKEN = "invented-forge-token-0000000000"


def _github(request: httpx.Request) -> httpx.Response:
    if request.headers["authorization"] != f"Bearer {TOKEN}":
        return httpx.Response(401, text="Bad credentials")
    return httpx.Response(200, json={"login": "octocat"}, headers={"x-oauth-scopes": "repo"})


@pytest.mark.parametrize("link", ["link", "pat"])
def test_a_member_links_tests_and_unlinks_their_own_github_account(
    client: TestClient, tenant: Tenant, monkeypatch: pytest.MonkeyPatch, link: str
) -> None:
    monkeypatch.setattr(
        github_credentials.httpx,
        "AsyncClient",
        lambda **options: stubbed_client(_github, **options),
    )
    base = "/v1/user/credentials/github"
    body = {"access_token": TOKEN} if link == "link" else {"pat": TOKEN}
    anonymous_is_refused(
        client,
        monkeypatch,
        ("GET", base),
        ("DELETE", base),
        ("POST", f"{base}/{link}"),
        ("POST", f"{base}/test"),
    )
    assert client.post(f"{base}/{link}", json=body, headers=tenant.viewer).status_code == 403
    assert client.get(base, headers=tenant.viewer).json()["is_linked"] is False

    linked = client.post(f"{base}/{link}", json=body, headers=tenant.owner)
    assert linked.status_code == 200 and linked.json()["username"] == "octocat", linked.text
    assert TOKEN not in linked.text
    status = client.get(base, headers=tenant.owner)
    assert status.json()["is_linked"] is True and TOKEN not in status.text
    assert client.get(base, headers=tenant.colleague).json()["is_linked"] is False

    # Without a token the stored one is tried, and it is only ever the caller's own.
    mine = client.post(f"{base}/test", json={}, headers=tenant.owner).json()
    assert (mine["valid"], mine["username"]) == (True, "octocat")
    assert client.post(f"{base}/test", json={}, headers=tenant.colleague).status_code == 400
    wrong = client.post(f"{base}/test", json={"pat": "invented-wrong"}, headers=tenant.owner)
    assert wrong.json()["valid"] is False

    theirs = client.delete(base, headers=tenant.colleague)
    assert theirs.status_code == 200
    assert client.delete(base, headers=tenant.demoted).status_code == 403
    assert client.get(base, headers=tenant.owner).json()["is_linked"] is True
    assert client.delete(base, headers=tenant.owner).status_code == 200
    assert client.get(base, headers=tenant.owner).json()["is_linked"] is False


@pytest.mark.parametrize("forge", ["gitlab", "bitbucket"])
def test_a_member_links_and_unlinks_their_own_account_on_another_forge(
    client: TestClient, tenant: Tenant, monkeypatch: pytest.MonkeyPatch, forge: str
) -> None:
    whoami = AsyncMock(return_value="octo")
    monkeypatch.setattr(app.state.git_engine.forges[forge], "whoami", whoami)
    base = f"/v1/user/credentials/{forge}"
    body = {"token": TOKEN, "email": "octo@example.com"}
    anonymous_is_refused(client, monkeypatch, ("GET", base), ("PUT", base), ("DELETE", base))

    saved = client.put(base, json=body, headers=tenant.owner)
    assert saved.status_code == 200 and saved.json()["username"] == "octo", saved.text
    status = client.get(base, headers=tenant.owner)
    assert status.json()["linked"] is True and TOKEN not in status.text
    assert client.get(base, headers=tenant.colleague).json()["linked"] is False
    assert client.delete(base, headers=tenant.colleague).status_code in (200, 204)
    assert client.get(base, headers=tenant.owner).json()["linked"] is True
    assert client.delete(base, headers=tenant.owner).status_code in (200, 204)
    assert client.get(base, headers=tenant.owner).json()["linked"] is False


@pytest.mark.parametrize(
    ("forge", "host"),
    [("github", "github.com"), ("gitlab", "gitlab.com"), ("bitbucket", "bitbucket.org")],
)
def test_a_sandbox_reads_a_forge_with_its_capability_and_never_pushes(
    client: TestClient, tenant: Tenant, monkeypatch: pytest.MonkeyPatch, forge: str, host: str
) -> None:
    session_id = tenant.session(client)

    def opened(record: SessionRecord) -> None:
        entries = opened_entries([f"https://{host}/acme/widgets"])
        record.metadata = {**record.metadata, OPENED_REPOSITORIES_KEY: entries}

    tenant.run(
        client, lambda: app.state.session_store.mutate_session(session_id, tenant.org, opened)
    )
    asked: list[str] = []

    def upstream(request: httpx.Request) -> httpx.Response:
        asked.append(f"{request.method} {request.url.host}{request.url.path}")
        return httpx.Response(200, stream=httpx.ByteStream(b"0000"))

    monkeypatch.setattr(app.state.git_gateway, "client", stubbed_client(upstream))
    monkeypatch.setattr(app.state.git_gateway, "credential", AsyncMock(return_value=TOKEN))

    def capability(org: str) -> dict[str, str]:
        return {CAPABILITY_HEADER: git_gateway_token.mint(session_id, org, tenant.user("owner"))}

    # GitHub's repositories are at the root of the gateway; the other forges name theirs.
    prefix = "" if forge == "github" else f"/{forge}"
    repository = f"/v1/git{prefix}/acme/widgets"
    advert = f"{repository}/info/refs?service=git-upload-pack"
    pack = f"{repository}/git-upload-pack"
    mine = capability(tenant.org)

    # A signed-in member is not a sandbox, and another organization's capability is worth nothing.
    for headers in ({}, tenant.owner):
        assert client.get(advert, headers=headers).status_code == 401
        assert client.post(pack, content=b"0000", headers=headers).status_code == 401
    assert client.get(advert, headers=capability("another_org")).status_code == 403
    assert client.post(pack, content=b"0000", headers=capability("another_org")).status_code == 403
    assert asked == []

    assert client.get(advert, headers=mine).status_code == 200
    assert client.post(pack, content=b"0000", headers=mine).content == b"0000"
    assert [line.split("/")[0] for line in asked] == [f"GET {host}", f"POST {host}"]

    push_advert = f"{repository}/info/refs?service=git-receive-pack"
    assert client.get(push_advert, headers=mine).status_code == 403
    assert client.post(f"{repository}/git-receive-pack", headers=mine).status_code == 403
    assert len(asked) == 2


@pytest.mark.parametrize("answer", ["unreachable", 502])
def test_a_token_github_could_not_check_is_neither_called_valid_nor_saved(
    client: TestClient, tenant: Tenant, monkeypatch: pytest.MonkeyPatch, answer: str | int
) -> None:
    def github(request: httpx.Request) -> httpx.Response:
        if isinstance(answer, str):
            raise httpx.ConnectError("no route to host", request=request)
        return httpx.Response(answer, text="Bad gateway")

    monkeypatch.setattr(
        github_credentials.httpx,
        "AsyncClient",
        lambda **options: stubbed_client(github, **options),
    )
    base = "/v1/user/credentials/github"

    tested = client.post(f"{base}/test", json={"pat": TOKEN}, headers=tenant.owner)
    linked = client.post(f"{base}/pat", json={"pat": TOKEN}, headers=tenant.owner)

    assert tested.json()["valid"] is False, tested.text
    assert linked.status_code == 502 and "not" in linked.json()["detail"], linked.text
    assert client.get(base, headers=tenant.owner).json()["is_linked"] is False
