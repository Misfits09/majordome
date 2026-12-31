"""GitHub Enterprise Server: one setting (``GITHUB_API_URL``) moves linking, sign-in, App
installation, repository addresses and pull requests to the company's server, and nothing is
sent to github.com."""

from __future__ import annotations

import csv
import io
from collections.abc import Iterator
from typing import Any
from unittest.mock import AsyncMock
from urllib.parse import urlparse

import httpx
import pytest
from agent_core.tools.repository import InvalidRepositoryError, parse_repository
from api.main import app
from api.routers import session_git
from api.services.session_git import PullView
from api.services.session_support import ACTIVE_REPOSITORY_KEY
from fastapi.testclient import TestClient

from specifications.interfaces.git import PublishResult
from specifications.interfaces.sandbox import ExecResult

GHE = "ghe.acme.test"
HEADERS = {
    "X-Tenant-Org-Id": "test_org",
    "X-Tenant-User-Id": "ghe_user",
    "X-User-Role": "admin",
}


class Clone:
    async def exec_command(self, session_id: str, command: str, **_: Any) -> ExecResult:
        answers = {
            "config --get remote.origin.url": f"https://{GHE}/acme/app.git",
            "rev-parse --abbrev-ref HEAD": "feat/x",
            "symbolic-ref": "origin/main",
        }
        said = next((out for needle, out in answers.items() if needle in command), "")
        return ExecResult(0, said, "", 1)

    async def destroy_workspace(self, session_id: str) -> None:
        """Nothing is kept: the session is deleted during the test."""


@pytest.fixture
def company(monkeypatch: pytest.MonkeyPatch) -> Iterator[tuple[TestClient, list[str]]]:
    """The application configured for a company GitHub, with every outbound request answered
    by a fake of it; any other host is recorded and refused."""
    monkeypatch.setenv("GITHUB_API_URL", f"https://{GHE}/api/v3")
    monkeypatch.setenv("GITHUB_CLIENT_ID", "invented-client-id")
    monkeypatch.setenv("GITHUB_CLIENT_SECRET", "invented-client-secret")
    monkeypatch.setenv("GITHUB_SIGN_IN_ENABLED", "true")
    monkeypatch.setenv("GITHUB_APP_SLUG", "acme-agent")
    monkeypatch.setenv("GITHUB_APP_ID", "1")
    monkeypatch.setenv("GITHUB_APP_PRIVATE_KEY", "invented-not-a-key")
    asked: list[str] = []

    def answer(request: httpx.Request) -> httpx.Response:
        asked.append(f"{request.url.host}{request.url.path}")
        if request.url.host != GHE:
            return httpx.Response(500)
        path = request.url.path.removeprefix("/api/v3")
        body: Any = {}
        if path == "/user":
            body = {"login": "dev", "id": 12}
        elif path == "/user/emails":
            body = []
        elif path.endswith("/pulls") and request.method == "GET":
            body = [{"number": 4, "state": "open", "title": "Work", "head": {"sha": "abc12345"}}]
        elif path.endswith("/pulls"):
            body = {"number": 5, "html_url": f"https://{GHE}/acme/app/pull/5"}
        elif path == "/graphql" or request.url.path == "/api/graphql":
            body = {"data": {"repository": {"pullRequest": {"reviewThreads": {"nodes": []}}}}}
        return httpx.Response(200, json=body, request=request)

    async def send(_self: httpx.AsyncClient, request: httpx.Request, **_: Any) -> httpx.Response:
        response = answer(request)
        response.request = request
        return response

    with TestClient(app) as client:
        monkeypatch.setattr(httpx.AsyncClient, "send", send)
        yield client, asked


def test_every_github_address_is_the_companys(
    company: tuple[TestClient, list[str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    client, asked = company

    linked = client.post(
        "/v1/user/credentials/github/link",
        json={"access_token": "ghp_invented_company_token"},
        headers=HEADERS,
    )
    tested = client.post("/v1/user/credentials/github/test", json={}, headers=HEADERS)
    sign_in = client.get("/api/auth/github/login", follow_redirects=False)
    install = client.get("/v1/admin/github/install", headers=HEADERS, follow_redirects=False)
    access = client.get("/v1/me/access", headers=HEADERS)

    assert linked.status_code == 200 and linked.json()["username"] == "dev"
    assert tested.json()["valid"] is True
    assert sign_in.headers["location"].startswith(f"https://{GHE}/login/oauth/authorize?")
    assert install.headers["location"].startswith(
        f"https://{GHE}/github-apps/acme-agent/installations/new?"
    )
    assert access.json()["github_url"] == f"https://{GHE}"

    session_id = client.post("/v1/sessions", json={"title": "ghe"}, headers=HEADERS).json()[
        "session_id"
    ]
    monkeypatch.setattr(app.state, "sandbox_driver", Clone())

    def remember(record: Any) -> None:
        record.metadata = {**(record.metadata or {}), ACTIVE_REPOSITORY_KEY: "/workspace/app"}

    assert client.portal is not None
    client.portal.call(app.state.session_store.mutate_session, session_id, "test_org", remember)
    pushed: list[str] = []

    async def publish_branch(_session: str, spec: Any) -> PublishResult:
        pushed.append(spec.token or spec.fallback_token or "")
        return PublishResult("acme/app", "feat/x", "abc12345", "git_push", commits=1)

    monkeypatch.setattr(app.state.git_engine, "publish_branch", publish_branch)

    view = client.get(f"/v1/sessions/{session_id}/git", headers=HEADERS).json()
    push = client.post(f"/v1/sessions/{session_id}/git/push", headers=HEADERS)

    assert view["repository"] == "acme/app" and view["pull_request"]["number"] == 4
    opened = client.post(
        f"/v1/sessions/{session_id}/git/pull-request", json={"title": "Work"}, headers=HEADERS
    )

    assert push.status_code == 200, push.text
    assert pushed and pushed[0] == "ghp_invented_company_token"
    assert opened.status_code == 200 and f"{GHE}/acme/app/pull/" in opened.text, opened.text

    # Counted from here too, and seen merged by whoever looks, without a webhook.
    address, counted = f"https://{GHE}/acme/app/pull/5", "/v1/admin/results/pull-requests.csv"
    assert address in client.get(counted, headers=HEADERS).text
    merged = PullView(5, address, "Work", "merged", False, "abc12345", (), ())
    monkeypatch.setattr(session_git, "_pull_request", AsyncMock(return_value=merged))
    client.get(f"/v1/sessions/{session_id}/git", headers=HEADERS)
    lines = csv.DictReader(io.StringIO(client.get(counted, headers=HEADERS).text))
    assert [line["state"] for line in lines if line["url"] == address] == ["merged"]
    client.delete(f"/v1/sessions/{session_id}", headers=HEADERS)
    # A turn another test left in the database may ask its model something meanwhile.
    hosts = {urlparse(f"https://{address}").hostname or "" for address in asked}
    assert {host for host in hosts if host == GHE or "github" in host} == {GHE}


def test_repository_addresses_are_on_the_companys_server(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GITHUB_API_URL", f"https://{GHE}/api/v3")

    assert parse_repository("acme/app").url == f"https://{GHE}/acme/app.git"
    assert parse_repository(f"https://{GHE}/acme/app").slug == "acme/app"
    with pytest.raises(InvalidRepositoryError):
        parse_repository("https://github.com/acme/app")
