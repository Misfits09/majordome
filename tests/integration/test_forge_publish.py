"""Publishing to GitLab and Bitbucket: a real ``git push`` over HTTP to a server that accepts only
the sign-in each forge documents, then the pull or merge request through its API."""

from __future__ import annotations

import json
import pathlib
import subprocess
from collections.abc import Callable
from typing import Any

import httpx
import pytest
from git_engine import forge_http
from git_engine.bitbucket import BitbucketHost, BitbucketSettings
from git_engine.config import GitEngineSettings
from git_engine.engine import GitEngine
from git_engine.gitlab import GitLabHost, GitLabSettings
from git_engine.publish import PublishError

from specifications.interfaces.git import PublishSpec, PullRequestSpec
from specifications.interfaces.git_host import ForgeApiProtocol
from tests.support.git_http_server import GitHttpServer
from tests.support.local_git_driver import LocalGitDriver

REPOSITORY = "acme/widgets"


def git(cwd: pathlib.Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True
    ).stdout.strip()


def _gitlab(url: str) -> ForgeApiProtocol:
    return GitLabHost(GitLabSettings(url=url))


def _bitbucket(url: str) -> ForgeApiProtocol:
    return BitbucketHost(BitbucketSettings(url=url, api_url="https://api.bb.example/2.0"))


def _repositories(tmp_path: pathlib.Path) -> tuple[pathlib.Path, pathlib.Path]:
    """A bare repository and a clone of it with one commit to publish on ``feat/x``."""
    bare = tmp_path / "remotes" / f"{REPOSITORY}.git"
    bare.parent.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(bare)], check=True)
    git(bare, "config", "uploadpack.allowFilter", "true")
    git(bare, "config", "uploadpack.allowAnySHA1InWant", "true")
    git(bare, "config", "http.receivepack", "true")
    work = tmp_path / "work"
    subprocess.run(["git", "clone", "-q", str(bare), str(work)], check=True)
    git(work, "config", "user.name", "Bot")
    git(work, "config", "user.email", "bot@x.test")
    (work / "a.txt").write_text("one\n")
    git(work, "add", "-A")
    git(work, "commit", "-q", "-m", "Initial")
    git(work, "push", "-q", "origin", "HEAD:refs/heads/main")
    # The sandbox sees the forge's address; its git reaches it through the gateway (here: the
    # bare repository). The platform pushes to the real server.
    address = f"https://127.0.0.1/{REPOSITORY}.git"
    git(work, "config", "remote.origin.url", address)
    git(work, "config", f"url.{bare}.insteadOf", address)
    git(work, "checkout", "-q", "-b", "feat/x")
    (work / "a.txt").write_text("two\n")
    git(work, "commit", "-qam", "Change a")
    return bare, work


@pytest.mark.parametrize(
    ("kind", "host", "credential", "login", "opened"),
    [
        (
            "gitlab", _gitlab, "glpat-1", ("oauth2", "glpat-1"),
            {"iid": 4, "web_url": "https://gl.example/acme/widgets/-/merge_requests/4"},
        ),
        (
            "bitbucket", _bitbucket, "ada@x.io:ATATT1", ("x-bitbucket-api-token-auth", "ATATT1"),
            {"id": 4},
        ),
        ("bitbucket", _bitbucket, "repo-token", ("x-token-auth", "repo-token"), {"id": 4}),
    ],
    ids=["gitlab", "bitbucket api token", "bitbucket access token"],
)  # fmt: skip
async def test_a_branch_is_pushed_and_its_change_request_opened(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    kind: str,
    host: Callable[[str], ForgeApiProtocol],
    credential: str,
    login: tuple[str, str],
    opened: dict[str, Any],
) -> None:
    bare, work = _repositories(tmp_path)
    sent: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(201, json=opened)

    real = httpx.AsyncClient
    monkeypatch.setattr(
        forge_http.httpx,
        "AsyncClient",
        lambda **kwargs: real(transport=httpx.MockTransport(handler), **kwargs),
    )
    server = GitHttpServer(tmp_path / "remotes", *login)
    try:
        engine = GitEngine(
            driver=LocalGitDriver(work, tmp_path / "shim"),  # type: ignore[arg-type]
            settings=GitEngineSettings(),
        )
        engine.forges = {kind: host(server.url)}
        with pytest.raises(PublishError, match=r"No .* credential can write"):
            await engine.publish_branch("s1", PublishSpec())
        with pytest.raises(PublishError):
            await engine.publish_branch("s1", PublishSpec(forge_tokens={kind: "wrong"}))
        assert git(bare, "branch", "--list", "feat/x") == ""

        spec = PublishSpec(forge_tokens={kind: credential})
        published = await engine.publish_branch("s1", spec)
        pull = await engine.open_pull_request(published, spec, PullRequestSpec("Change a", "Why"))
    finally:
        server.close()
    assert git(bare, "show", "refs/heads/feat/x:a.txt") == "two"
    assert "/4" in pull.url and REPOSITORY in pull.url
    body = json.loads(sent[-1].content)
    assert "feat/x" in json.dumps(body) and "main" in json.dumps(body)
