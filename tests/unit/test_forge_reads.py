"""What the agent can see of a change on a forge: whole diffs, the latest words, reviews,
long lists and a branch's own changes."""

from __future__ import annotations

import asyncio
import pathlib
import subprocess
from collections.abc import Iterator
from typing import Any

import httpx
import pytest
from agent_core.context import ExecutionContext, current_execution_ctx
from agent_core.tools import github_client, tier2
from agent_core.tools.clamp import clamp_tool_result
from agent_core.tools.registry import ToolRegistry

from specifications.interfaces.agent import GithubAccess, TurnCallbacks
from tests.support.local_git_driver import LocalShellDriver

APP = "/repos/acme/app"


class Forge:
    def __init__(self) -> None:
        self.files: list[dict[str, Any]] = []
        self.comments: list[str] = []
        self.threads = 0
        self.path = "app.py"
        self.reviews: list[dict[str, Any]] = []
        self.statuses: list[dict[str, Any]] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        path, params = request.url.path, dict(request.url.params)
        page, per_page = int(params.get("page", 1)), int(params.get("per_page", 30))

        def part(items: list[Any]) -> list[Any]:
            return items[(page - 1) * per_page : page * per_page]

        answer: Any
        if path.endswith("/graphql"):
            answer = {"data": {"repository": {"pullRequest": self._discussion(request)}}}
        elif path == f"{APP}/pulls/7/files":
            answer = part(self.files)
        elif path in (f"{APP}/pulls/7", f"{APP}/issues/7"):
            answer = {
                "number": 7,
                "state": "open",
                "title": "Work",
                "comments": len(self.comments),
                "head": {"sha": "abc12345", "ref": "f"},
                "base": {"ref": "main"},
            }
        elif path == f"{APP}/issues/7/comments":
            answer = part([{"user": {"login": "rev"}, "body": body} for body in self.comments])
        elif path.endswith("/check-runs"):
            answer = {"check_runs": []}
        elif path.endswith("/status"):
            answer = {"statuses": part(self.statuses)}
        elif path.endswith("/check-suites"):
            answer = {"check_suites": []}
        elif path.endswith("/actions/runs"):
            answer = {"workflow_runs": []}
        elif path == "/user/repos":
            return httpx.Response(403, json={"message": "Resource not accessible by integration"})
        elif path == "/installation/repositories":
            answer = {"repositories": [{"full_name": "acme/app", "default_branch": "main"}]}
        else:
            return httpx.Response(404, json={"message": "Not Found"})
        return httpx.Response(200, json=answer)

    def _discussion(self, request: httpx.Request) -> dict[str, Any]:
        after = int(request.read().decode().partition('"after":')[2].strip(' "}').split('"')[0]
                    .replace("null", "0") or 0)  # fmt: skip
        nodes = [
            {
                "id": f"T{n}",
                "isResolved": False,
                "path": self.path,
                "line": n,
                "comments": {
                    "totalCount": 30,
                    "nodes": [
                        {"databaseId": n * 100 + c, "author": {"login": "r"}, "body": "x" * 900}
                        for c in range(20)
                    ],
                },
            }
            for n in range(after, min(after + 100, self.threads))
        ]
        end = after + len(nodes)
        return {
            "reviews": {"totalCount": len(self.reviews), "nodes": self.reviews},
            "reviewThreads": {
                "pageInfo": {"hasNextPage": end < self.threads, "endCursor": str(end)},
                "nodes": nodes,
            },
        }


@pytest.fixture
def forge(monkeypatch: pytest.MonkeyPatch) -> Forge:
    fake = Forge()
    real = httpx.AsyncClient
    monkeypatch.setattr(
        github_client.httpx,
        "AsyncClient",
        lambda **kwargs: real(transport=httpx.MockTransport(fake.handler), **kwargs),
    )
    return fake


@pytest.fixture
def registry() -> Iterator[ToolRegistry]:
    async def read() -> GithubAccess:
        return GithubAccess("ghs_invented_for_tests", actor="the App")

    ctx = ExecutionContext(
        session_id="s",
        event_queue=asyncio.Queue(),
        parent_model="m",
        callbacks=TurnCallbacks(github_access=read),
    )
    token = current_execution_ctx.set(ctx)
    yield ToolRegistry()
    current_execution_ctx.reset(token)


async def _pull(registry: ToolRegistry, action: str, **more: Any) -> str:
    result = await registry.call_tool(
        "github_pull_request",
        {"repository": "acme/app", "actions": [action], "number": 7, **more},
    )
    # What the model reads: the dispatcher's own clamp included.
    return clamp_tool_result("github_pull_request", result)


async def test_every_file_of_a_large_diff_is_named_and_can_be_read_whole(
    registry: ToolRegistry, forge: Forge
) -> None:
    patch = "\n".join(f"+changed line {n} of this file" for n in range(900))
    forge.files = [
        {"filename": f"src/module_{n}.py", "status": "modified", "patch": patch} for n in range(10)
    ]

    listed = await _pull(registry, "diff")

    assert all(f"--- src/module_{n}.py (modified, cut)" in listed for n in range(10))
    assert "Cut above: src/module_0.py" in listed and "`file`" in listed

    read, page = "", 1
    while True:
        part = await _pull(registry, "diff", file="src/module_6.py", page=page)
        read += part
        if f"page={page + 1} for more" not in part:
            break
        page += 1
    assert all(f"+changed line {n} of this file" in read for n in range(900))


async def test_the_latest_comments_are_the_ones_shown(registry: ToolRegistry, forge: Forge) -> None:
    forge.comments = [f"remark number {n}" for n in range(1, 146)]

    viewed = await _pull(registry, "view")
    issue = await registry.call_tool("github_issues", {"repository": "acme/app", "number": 7})

    for text in (viewed, issue):
        assert "Latest 5 of 145 comments" in text
        assert "remark number 141" in text and "remark number 145" in text
        assert "remark number 140" not in text


async def test_reviews_and_every_thread_can_be_read_and_cuts_are_marked(
    registry: ToolRegistry, forge: Forge
) -> None:
    forge.threads = 160
    forge.reviews = [
        {"author": {"login": "lead"}, "state": "CHANGES_REQUESTED", "body": "Please split this."}
    ]

    first = await _pull(registry, "review_threads")
    last = await _pull(registry, "review_threads", page=8)

    assert "review by lead: CHANGES_REQUESTED Please split this." in first
    assert "[review threads 1-20 of 160, open ones first; page=2 for more]" in first
    assert all(f"thread T{n} [" in first for n in range(20))
    assert "… [cut]" in first and "earlier comment(s) not shown" in first
    assert "thread T159 [" in last and len(first) <= 25_000


async def test_a_threads_long_path_is_cut_and_keeps_its_file_name(
    registry: ToolRegistry, forge: Forge
) -> None:
    forge.threads, forge.path = 1, "deep/" * 600 + "module.py"

    listed = await _pull(registry, "review_threads")

    assert "module.py:0" in listed and len(listed.splitlines()[0]) < 300


async def test_commit_statuses_are_listed_with_the_checks(
    registry: ToolRegistry, forge: Forge
) -> None:
    forge.statuses = [{"context": "ci/jenkins", "state": "failure"}]

    checks = await _pull(registry, "checks")

    assert "1 failing" in checks and "failure  ci/jenkins" in checks


async def test_an_app_token_lists_the_repositories_it_was_granted(
    registry: ToolRegistry, forge: Forge
) -> None:
    found = await registry.call_tool("github_find_repositories", {})

    assert "acme/app" in found


async def test_a_branchs_own_changes_are_compared_without_a_shell(tmp_path: pathlib.Path) -> None:
    """The Reviewer has no shell: it could not see what a pushed branch changed."""
    origin, clone = tmp_path / "origin", tmp_path / "workspace"

    def git(folder: pathlib.Path, *args: str) -> None:
        subprocess.run(
            ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
            cwd=folder,
            check=True,
            capture_output=True,
        )

    origin.mkdir()
    git(origin, "init", "-b", "main")
    (origin / "app.py").write_text("one\n")
    git(origin, "add", "-A")
    git(origin, "commit", "-m", "first")
    git(origin, "switch", "-c", "feature")
    (origin / "new.py").write_text("added by the branch\n")
    git(origin, "add", "-A")
    git(origin, "commit", "-m", "the branch's work")
    git(origin, "switch", "main")
    (origin / "other.py").write_text("main moved on\n")
    git(origin, "add", "-A")
    git(origin, "commit", "-m", "unrelated")
    git(tmp_path, "clone", str(origin), str(clone))
    driver = LocalShellDriver(clone, tmp_path / "shims")

    async def diff(**refs: str) -> str:
        return await tier2.git_diff(driver, "s", workdir="/workspace", **refs)

    # ``feature`` only exists as origin/feature here.
    changed = await diff(base="main", head="feature")
    log = await tier2.git_log(driver, "s", workdir="/workspace", ref="feature")

    assert "+added by the branch" in changed and "main moved on" not in changed
    assert "the branch's work" in log and "unrelated" not in log
    assert "no branch or commit named nowhere" in await diff(base="nowhere")
    assert "cannot start with" in await diff(base="--output=/tmp/x")
