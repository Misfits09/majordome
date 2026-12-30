"""The cockpit's Git tab, through its routes: the repository and its forge come from the
clone's origin, so the pull request of a session that cloned it is shown."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest
from agent_core.tools import github_client
from api.main import app
from api.services.credentials import store_user_credential
from api.services.session_support import ACTIVE_REPOSITORY_KEY
from fastapi.testclient import TestClient

from specifications.interfaces.git import PublishResult
from specifications.interfaces.git_host import ChangeDetails, CiJob, ReviewThread, ThreadNote
from specifications.interfaces.sandbox import ExecResult

HEADERS = {
    "X-Tenant-Org-Id": "test_org",
    "X-Tenant-User-Id": "git_tab_user",
    "X-User-Role": "admin",
}


class Clone:
    """A sandbox whose clone at /workspace/app has ``origin`` as its remote."""

    def __init__(self, origin: str) -> None:
        self.origin = origin

    async def exec_command(self, session_id: str, command: str, **_: Any) -> ExecResult:
        answers = {
            "config --get remote.origin.url": self.origin,
            "rev-parse --abbrev-ref HEAD": "feat/x",
            "symbolic-ref": "origin/main",
            "rev-list --left-right": "0\t1",
        }
        said = next((out for needle, out in answers.items() if needle in command), "")
        return ExecResult(0, said, "", 1)

    async def destroy_workspace(self, session_id: str) -> None:
        """Nothing is kept: the session is deleted at the end of the test."""


@pytest.fixture
def tab(monkeypatch: pytest.MonkeyPatch) -> Iterator[Any]:
    github_calls: list[tuple[str, str, dict[str, Any]]] = []

    async def request(_access: Any, method: str, path: str, **kwargs: Any) -> Any:
        github_calls.append((method, path, kwargs.get("params") or {}))
        if path.endswith("/pulls"):
            return [{"number": 4, "state": "open", "title": "Work", "head": {"sha": "abc12345"}}]
        if path.endswith("/check-runs"):
            return {
                "check_runs": [{"name": "test", "status": "completed", "conclusion": "failure"}]
            }
        return {}

    async def graphql(*_args: Any) -> Any:
        return {"repository": {"pullRequest": {"reviewThreads": {"nodes": []}}}}

    monkeypatch.setattr(github_client, "request", request)
    monkeypatch.setattr(github_client, "graphql", graphql)
    with TestClient(app) as client:
        created = client.post("/v1/sessions", json={"title": "git tab"}, headers=HEADERS)
        session_id = created.json()["session_id"]

        def cloned(origin: str) -> None:
            monkeypatch.setattr(app.state, "sandbox_driver", Clone(origin))

            def remember(record: Any) -> None:
                record.metadata = {
                    **(record.metadata or {}),
                    ACTIVE_REPOSITORY_KEY: "/workspace/app",
                }

            assert client.portal is not None
            client.portal.call(
                app.state.session_store.mutate_session, session_id, "test_org", remember
            )

        def link(provider: str, secret: str) -> None:
            assert client.portal is not None
            client.portal.call(
                store_user_credential,
                app.state.db_manager,
                "git_tab_user",
                "test_org",
                provider,
                secret,
                {"username": "dev", "login": "dev"},
            )

        yield client, session_id, cloned, link, github_calls
        client.delete(f"/v1/sessions/{session_id}", headers=HEADERS)


def test_the_pull_request_of_the_cloned_repository_is_shown(tab: Any) -> None:
    client, session_id, cloned, _, github_calls = tab
    cloned("https://github.com/acme/app.git")

    view = client.get(f"/v1/sessions/{session_id}/git", headers=HEADERS).json()

    assert view["repository"] == "acme/app"
    assert view["pull_request"]["number"] == 4
    assert view["pull_request"]["checks"] == [
        {"name": "test", "status": "completed", "conclusion": "failure", "url": ""}
    ]
    assert ("GET", "/repos/acme/app/pulls", {"head": "acme:feat/x", "state": "all"}) in github_calls


def test_a_gitlab_clone_shows_its_merge_request_and_pushes_with_the_members_token(
    tab: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, session_id, cloned, link, github_calls = tab
    cloned("https://gitlab.com/group/sub/app.git")
    link("gitlab", "glpat-invented-for-this-test")
    gitlab = app.state.git_engine.forges["gitlab"]
    asked: list[tuple[str, str]] = []

    async def find_change(repository: str, branch: str, token: str) -> ChangeDetails:
        asked.append((repository, branch))
        return ChangeDetails(9, "Merge me", "open", branch, "main", head_sha="abc12345")

    async def jobs(*_args: Any) -> list[CiJob]:
        return [CiJob("1", "test/unit", "pending")]

    async def threads(*_args: Any) -> list[ReviewThread]:
        return [ReviewThread("t1", (ThreadNote("rev", "Please rename."),), "a.py", 3)]

    specs: list[Any] = []

    async def publish_branch(_session: str, spec: Any) -> PublishResult:
        specs.append(spec)
        raise RuntimeError("stop here: nothing is really pushed")

    for name, fake in (("find_change", find_change), ("jobs", jobs), ("threads", threads)):
        monkeypatch.setattr(gitlab, name, fake)
    monkeypatch.setattr(app.state.git_engine, "publish_branch", publish_branch)

    view = client.get(f"/v1/sessions/{session_id}/git", headers=HEADERS).json()
    client.post(f"/v1/sessions/{session_id}/git/push", headers=HEADERS)

    assert view["repository"] == "group/sub/app" and asked == [("group/sub/app", "feat/x")]
    assert view["pull_request"]["number"] == 9
    assert view["pull_request"]["checks"][0]["status"] == "in_progress"
    assert view["pull_request"]["threads"][0]["comments"] == [["rev", "Please rename."]]
    assert specs[0].forge_tokens["gitlab"] == "glpat-invented-for-this-test"
    assert github_calls == []
