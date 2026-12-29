"""What ``git_commit`` does and says, on real git: the agent must not take a change that was left
out for a committed one, nor lose the commits of the branch it switches to."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
from agent_core.tools import git_tools
from git_engine.engine import GitEngine

from specifications.interfaces.agent import GitPolicy
from tests.support.local_git_driver import LocalGitDriver

POLICY = GitPolicy(bot_name="Bot", bot_email="bot@example.org", signing="none")


class Repo:
    def __init__(self, tmp_path: Path, *, with_engine: bool = True) -> None:
        self.path = tmp_path / "workspace" / "repo"
        self.path.mkdir(parents=True)
        self.driver = LocalGitDriver(tmp_path / "workspace", tmp_path / "shims")
        self.engine = GitEngine(self.driver) if with_engine else None  # type: ignore[arg-type]
        self.git("init", "-q", "-b", "main")
        self.git("config", "user.name", "Dev")
        self.git("config", "user.email", "dev@example.com")

    def git(self, *args: str) -> str:
        done = subprocess.run(
            ["git", *args], cwd=self.path, check=True, capture_output=True, text=True
        )
        return done.stdout.strip()

    def write(self, name: str, content: str) -> None:
        (self.path / name).write_text(content)

    async def commit(
        self, message: str, branch: str | None = None, co_authors: list[str] | None = None
    ) -> str:
        return await git_tools.git_commit(
            self.driver,  # type: ignore[arg-type]
            "s1",
            message,
            branch,
            co_authors,
            self.engine,
            policy=POLICY,
            workdir="/workspace/repo",
        )


@pytest.fixture(params=[True, False], ids=["engine", "shell"])
async def repo(tmp_path: Path, request: pytest.FixtureRequest) -> Repo:
    made = Repo(tmp_path, with_engine=request.param)
    made.write(".gitignore", "*.log\n")
    assert "SHA: " in await made.commit("First commit")
    return made


async def test_a_change_that_is_not_there_is_not_reported_as_committed(repo: Repo) -> None:
    head = repo.git("rev-parse", "HEAD")
    repo.write("out.log", "ignored\n")

    said = await repo.commit("Add the log")

    assert said.startswith("Nothing to commit: no commit was made") and "SHA:" not in said
    assert ".gitignore" in said and repo.git("rev-parse", "HEAD") == head


async def test_committing_on_an_existing_branch_keeps_its_commits(repo: Repo) -> None:
    repo.write("a", "a\n")
    await repo.commit("Unpublished work", "feat/k")
    repo.git("checkout", "-q", "main")
    repo.write("b", "b\n")

    said = await repo.commit("More work", "feat/k")

    assert "SHA: " in said
    assert repo.git("log", "--format=%s", "feat/k").splitlines() == [
        "More work",
        "Unpublished work",
        "First commit",
    ]
    assert repo.git("log", "--format=%s", "main") == "First commit"


async def test_a_change_that_cannot_move_to_the_branch_is_left_where_it_is(repo: Repo) -> None:
    repo.write("a", "theirs\n")
    await repo.commit("Unpublished work", "feat/k")
    repo.git("checkout", "-q", "main")
    repo.write("a", "mine\n")

    said = await repo.commit("Clash", "feat/k")

    assert said.startswith("Error") and "would be overwritten" in said
    assert (repo.path / "a").read_text() == "mine\n"
    assert repo.git("branch", "--show-current") == "main"
    assert repo.git("log", "-1", "--format=%s", "feat/k") == "Unpublished work"


async def test_a_merge_is_concluded_on_its_branch_even_without_a_change(repo: Repo) -> None:
    repo.write("a", "a\n")
    await repo.commit("Side", "side")
    repo.git("checkout", "-q", "main")
    repo.write("b", "b\n")
    await repo.commit("Main")
    repo.git("merge", "-q", "--no-commit", "--no-ff", "-s", "ours", "side")

    said = await repo.commit("Merge side", "main")

    assert "SHA: " in said and repo.git("rev-parse", "HEAD^2") == repo.git("rev-parse", "side")


async def test_a_co_author_without_an_address_is_refused_not_forgotten(tmp_path: Path) -> None:
    repo = Repo(tmp_path)
    repo.write("a", "a\n")

    refused = await repo.commit("Pair work", co_authors=["Ann Lee <ann@example.org>", "Bob"])
    assert refused.startswith("Error") and "'Bob'" in refused and "Name <email>" in refused
    assert repo.git("status", "--porcelain") == "?? a", "nothing was committed"

    await repo.commit("Pair work", co_authors=["Ann Lee <ann@example.org>"])
    assert "Co-authored-by: Ann Lee <ann@example.org>" in repo.git("log", "-1", "--format=%B")


async def test_what_a_failing_hook_prints_reaches_the_agent(tmp_path: Path) -> None:
    repo = Repo(tmp_path)
    hook = repo.path / ".git" / "hooks" / "pre-commit"
    hook.write_text("#!/bin/sh\necho 'nothing to commit until a.py:1 is formatted'\nexit 1\n")
    hook.chmod(0o755)
    repo.write("a.py", "x=1\n")

    said = await repo.commit("Add a")

    assert said.startswith("Error") and "a.py:1 is formatted" in said
