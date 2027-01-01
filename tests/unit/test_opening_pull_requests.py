"""``git_open_pr`` from the tool to GitHub: real git, the real engine, GitHub's API simulated."""

from __future__ import annotations

import asyncio
import pathlib
import shlex
from dataclasses import replace

import httpx
import pytest
from agent_core.context import ExecutionContext, current_execution_ctx
from agent_core.subagent_worktree import _GIT_IDENTITY
from agent_core.tools.git_tools import git_open_pr, git_push, parse_pull_request_url
from agent_core.tools.registry import ToolRegistry
from api.services.settings import save_org_config
from api.services.tool_records import published_result
from git_engine.config import GitEngineSettings
from git_engine.engine import GitEngine

from specifications.interfaces.agent import GitPolicy, TurnCallbacks, TurnPolicy
from specifications.interfaces.git import PublishResult, PublishSpec, PullRequestSpec
from tests.support.simulated_github import APP_TOKEN
from tests.unit.test_branch_publisher import Rig, git
from tests.unit.test_settings_wiring_runtime import _git_policy

MEMBER = GitPolicy(
    signing="github",
    publish_as="member",
    user_token="gho_member",
    user_name="Octo Cat",
    user_email="octo@example.com",
    bot_name="Majordome Bot",
    bot_email="bot@majordome.test",
    app_installations=((7, "acme"),),
)
BOT = replace(MEMBER, publish_as="bot")
# Taken before a fixture swaps it for one that talks to the simulated GitHub.
_CLIENT = httpx.AsyncClient


class Session:
    """What the tool is given in a turn: the engine, and where a published head is told."""

    def __init__(self, tmp: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.rig = Rig(tmp, monkeypatch)
        self.engine = GitEngine(
            driver=self.rig.driver,  # type: ignore[arg-type]
            settings=GitEngineSettings(git_base_url=self.rig.git_base_url),
        )
        self.app_scopes: list[object] = []
        self.heads: list[tuple[str, str, str]] = []

        async def app_token(**scope: object) -> str | None:
            self.app_scopes.append(scope["repositories"])
            return self.rig.app_token

        monkeypatch.setattr(self.engine, "get_github_access_token", app_token)

    async def published(self, _session: str, repository: str, branch: str, sha: str) -> None:
        self.heads.append((repository, branch, sha))

    async def open(self, policy: GitPolicy, title: str = "Add it", **options: str) -> str:
        return await git_open_pr(
            self.rig.driver,  # type: ignore[arg-type]
            "s1",
            title,
            "Why",
            git_engine=self.engine,
            policy=policy,
            published=self.published,
            **options,  # type: ignore[arg-type]
        )

    def head(self, branch: str) -> str:
        return git(self.rig.bare, "rev-parse", f"refs/heads/{branch}")


@pytest.fixture
def session(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> Session:
    session = Session(tmp_path, monkeypatch)
    git(session.rig.work, "checkout", "-q", "-b", "feat/x")
    session.rig.commit("a.txt", "1\n", "First")
    return session


async def test_the_session_follows_the_commit_the_pull_request_was_opened_with(
    session: Session,
) -> None:
    """A push, one more commit, then the pull request, with the agent's own tools: a wait for CI
    is about the last one."""
    registry = ToolRegistry(driver=session.rig.driver, session_id="s1")  # type: ignore[arg-type]
    registry.bind_git_engine(session.engine)  # type: ignore[arg-type]
    turn = ExecutionContext(
        session_id="s1",
        event_queue=asyncio.Queue(),
        parent_model="m",
        policy=TurnPolicy(git=BOT),
        callbacks=TurnCallbacks(branch_published=session.published),
    )
    token = current_execution_ctx.set(turn)
    try:
        await registry.call_tool("git_push", {})
        session.rig.commit("a.txt", "2\n", "Second")
        opening = {"title": "Add it", "body": "Why"}
        result = str(await registry.call_tool("git_open_pr", opening))
    finally:
        current_execution_ctx.reset(token)

    assert result.startswith("Pull request opened: https://github.com/acme/widgets/pull/1")
    assert session.heads[-1] == ("acme/widgets", "feat/x", session.head("feat/x"))
    assert len({sha for _, _, sha in session.heads}) == 2
    assert f"-> {session.head('feat/x')[:12]}" in result, "the agent learns the new hashes"
    assert session.rig.github.pulls[0]["base"] == "main"


async def test_a_second_request_finds_the_pull_request_of_the_branch(session: Session) -> None:
    await session.open(BOT)
    session.rig.commit("a.txt", "2\n", "Second")

    again = await session.open(BOT, title="Another title")

    assert again.startswith("Pull request opened earlier: https://github.com/acme/widgets/pull/1")
    assert parse_pull_request_url(again) == ("acme/widgets", 1), "the session follows it"
    assert [pull["title"] for pull in session.rig.github.pulls] == ["Add it"]
    assert git(session.rig.bare, "log", "-1", "--format=%s", "feat/x") == "Second"


async def test_the_app_opens_it_when_the_members_account_cannot(session: Session) -> None:
    def member_cannot(request: httpx.Request) -> httpx.Response | None:
        refused = request.url.path.endswith("/pulls") and "gho_" in request.headers["authorization"]
        message = {"message": "Resource not accessible by personal access token"}
        return httpx.Response(403, json=message) if refused else None

    session.rig.github.intercept = member_cannot

    result = await session.open(MEMBER)

    assert result.startswith("Pull request opened: ") and "Opened by the GitHub App" in result
    assert session.app_scopes == [["widgets"]] * 2, "tokens for this repository only"

    nowhere = replace(MEMBER, app_may_act_on=lambda repository: False)
    session.rig.github.pulls.clear()
    session.app_scopes.clear()
    refused = await session.open(nowhere)
    assert "Resource not accessible" in refused and session.rig.github.pulls == []
    assert session.app_scopes == [], "the App stays out of a repository it may not act on"


@pytest.mark.setting("github.app_token_target_repositories")
async def test_the_organizations_repository_list_limits_where_the_app_publishes(
    session: Session,
) -> None:
    org = "publish_allowlist"
    for listed, publishes in (("acme/other", False), ("acme/other, acme/widgets", True)):
        settings = {"signing": "github", "app_token_target_repositories": listed}
        await save_org_config(None, org, "github", settings, [])
        policy = await _git_policy(org)

        result = await git_push("s1", None, False, session.engine, policy=policy)

        assert result.startswith("Published ") is publishes, result
        assert bool(session.app_scopes) is publishes


async def test_a_refused_pull_request_says_the_branch_is_online(session: Session) -> None:
    session.rig.github.intercept = lambda request: (
        httpx.Response(422, json={"message": "invented refusal"})
        if request.url.path.endswith("/pulls")
        else None
    )

    result = await session.open(BOT)

    assert result.startswith("Error: ") and "invented refusal" in result
    assert "the branch is published" in result and "https://" not in result
    assert session.heads == [("acme/widgets", "feat/x", session.head("feat/x"))]
    assert published_result(result), "the publication is audited"

    session.rig.github.intercept = lambda request: None
    assert (await session.open(BOT)).startswith("Pull request opened: ")


async def test_a_fork_opens_it_in_the_repository_it_came_from(
    session: Session, tmp_path: pathlib.Path
) -> None:
    parent = tmp_path / "remotes" / "upstream" / "widgets.git"
    parent.parent.mkdir()
    git(tmp_path, "clone", "-q", "--bare", str(session.rig.bare), str(parent))
    git(parent, "branch", "-m", "main", "trunk")
    git(parent, "symbolic-ref", "HEAD", "refs/heads/trunk")

    result = await session.open(MEMBER, target_repository="upstream/widgets")

    assert "https://github.com/upstream/widgets/pull/1" in result
    (pull,) = session.rig.github.pulls
    assert (pull["head"], pull["base"]) == ("acme:feat/x", "trunk")
    again = await session.open(MEMBER, target_repository="upstream/widgets")
    assert again.startswith("Pull request opened earlier: ")


@pytest.mark.parametrize(
    "target",
    [
        "acme/widgets/merges?",
        "acme/widgets/issues/1/comments?",
        "acme/widgets#",
        "acme/..",
        "../user",
        "acme/widgets\n",
        "https://github.com/acme/widgets",
    ],
)
async def test_only_a_repository_is_sent_the_pull_request_and_the_token(
    session: Session, target: str
) -> None:
    session.rig.github.intercept = lambda request: (
        None
        if request.url.path.startswith(("/repos/acme/widgets/git/", "/graphql"))
        else httpx.Response(201, json={"html_url": "https://github.com/acme/widgets/pull/9"})
    )
    for policy in (MEMBER, BOT):
        result = await session.open(policy, target_repository=target)

        assert result.startswith("Error: the branch is published"), result
        assert "name it as owner/name" in result
    reached = {request.url.path for request in session.rig.github.requests}
    assert all(path.startswith(("/repos/acme/widgets/git/", "/graphql")) for path in reached)
    assert session.app_scopes == [["widgets"]], "no token was made for it"


async def test_a_merged_subagents_commits_are_the_sessions_own(session: Session) -> None:
    await git_push("s1", None, False, session.engine, policy=BOT)
    work = session.rig.work
    git(work, "checkout", "-q", "-b", "subagent/a1")
    (work / "child.txt").write_text("child\n")
    git(work, "add", "-A")
    git(work, *shlex.split(_GIT_IDENTITY), "commit", "-q", "-m", "Subagent's work")
    git(work, "checkout", "-q", "feat/x")
    git(work, "merge", "-q", "--no-ff", "-m", "Merge the subagent", "subagent/a1")

    result = await git_push("s1", None, False, session.engine, policy=BOT)

    assert "someone else" not in result, result
    published = git(session.rig.bare, "rev-list", "main..feat/x").split()
    assert len(published) == 3 and session.rig.github.signed == set(published)
    messages = git(session.rig.bare, "log", "--format=%B", "main..feat/x")
    assert "majordome.invalid" not in messages, "the platform is not a co-author"


async def test_without_a_credential_or_a_commit_nothing_is_said_to_be_open(
    session: Session,
) -> None:
    session.rig.app_token = None
    missing = await session.open(GitPolicy(signing="github"))
    assert missing.startswith("Error: could not publish") and "No GitHub credential" in missing

    session.rig.app_token = APP_TOKEN
    git(session.rig.work, "checkout", "-q", "-b", "feat/empty", "origin/main")
    empty = await session.open(BOT)
    assert empty.startswith("Error: no pull request was opened") and "no commit" in empty
    assert session.rig.github.pulls == [] and session.heads == []


@pytest.mark.parametrize(
    ("location", "opened"),
    [
        ("https://api.github.com/repositories/77/pulls", True),
        ("https://elsewhere.acme.test/pulls", False),
    ],
)
async def test_a_renamed_repository_redirect_is_followed_on_its_server_only(
    session: Session, monkeypatch: pytest.MonkeyPatch, location: str, opened: bool
) -> None:
    asked: list[str] = []

    def answer(request: httpx.Request) -> httpx.Response:
        asked.append(request.url.host)
        if request.url.path == "/repos/acme/old/pulls":
            return httpx.Response(307, headers={"location": location})
        return httpx.Response(201, json={"html_url": "https://github.com/acme/new/pull/1"})

    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **options: _CLIENT(transport=httpx.MockTransport(answer), **options),
    )
    published = PublishResult("acme/old", "feat/x", "abc", "git_push", commits=1)
    spec = PublishSpec(token="ghu_invented")

    opening = session.engine.open_pull_request(published, spec, PullRequestSpec("T", "B"))
    if opened:
        assert (await opening).url == "https://github.com/acme/new/pull/1"
    else:
        with pytest.raises(RuntimeError):
            await opening
    assert set(asked) == {"api.github.com"}
