"""Publishing a branch with real git: a plain push, or GitHub-signed commits through the API.

A bare repository stands in for GitHub, and ``SimulatedGitHub`` answers for its API over it, so
what is created, the re-sync and the refusals are exercised against real repositories rather than
mocks of git.
"""

from __future__ import annotations

import pathlib
import subprocess
from collections.abc import Iterator
from dataclasses import replace

import httpx
import pytest
from agent_core.tools.git_tools import describe_publication
from api.services.git_signing import gpg_available, inspect_private_key
from git_engine.publish import BranchPublisher, PublishError, repository_of

from specifications.interfaces.git import CoAuthor, PublishSpec, SigningKey, SigningMode
from tests.support.gpg_keys import make_key
from tests.support.local_git_driver import LocalGitDriver
from tests.support.simulated_github import SimulatedGitHub

REPOSITORY = "acme/widgets"


def git(cwd: pathlib.Path, *args: str, stdin: str | None = None) -> str:
    return subprocess.run(
        ["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True, input=stdin
    ).stdout.strip()


class Rig:
    def __init__(self, tmp: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
        # "GitHub" for the platform's push: <git_base_url>/acme/widgets.git, which serves
        # partial and by-commit fetches as GitHub does.
        self.git_base_url = f"file://{tmp}/remotes"
        bare = tmp / "remotes" / f"{REPOSITORY}.git"
        bare.parent.mkdir(parents=True)
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(bare)], check=True)
        git(bare, "config", "uploadpack.allowFilter", "true")
        git(bare, "config", "uploadpack.allowAnySHA1InWant", "true")
        seed = tmp / "seed"
        subprocess.run(["git", "clone", "-q", str(bare), str(seed)], check=True)
        git(seed, "config", "user.name", "Seed")
        git(seed, "config", "user.email", "seed@example.com")
        (seed / "README.md").write_text("hello\n")
        (seed / "run.sh").write_text("#!/bin/sh\n")
        git(seed, "add", "-A")
        git(seed, "commit", "-q", "-m", "Initial commit")
        git(seed, "push", "-q", "origin", "HEAD:refs/heads/main")

        self.work = tmp / "work"
        subprocess.run(["git", "clone", "-q", str(bare), str(self.work)], check=True)
        git(self.work, "config", "user.name", "Majordome Bot")
        git(self.work, "config", "user.email", "bot@majordome.test")
        # The remote reads as GitHub's address, while real git talks to the local bare repo.
        github_url = f"https://github.com/{REPOSITORY}.git"
        git(self.work, "config", "remote.origin.url", github_url)
        git(self.work, "config", f"url.{bare}.insteadOf", github_url)

        self.github = SimulatedGitHub(tmp / "remotes")
        # Someone else's clone, who pushes to the same repository.
        self.other = tmp / "other"
        subprocess.run(["git", "clone", "-q", str(bare), str(self.other)], check=True)
        git(self.other, "config", "user.name", "Alice")
        git(self.other, "config", "user.email", "alice@x.test")
        real = httpx.AsyncClient
        monkeypatch.setattr(
            httpx,
            "AsyncClient",
            lambda **kwargs: real(transport=httpx.MockTransport(self.github.handler), **kwargs),
        )
        self.driver = LocalGitDriver(self.work, tmp / "shim")
        self.bare = bare
        self.minted: list[tuple[str, int | None]] = []
        self.app_token: str | None = "ghs_app_installation"

    async def mint(self, repository: str, installation_id: int | None) -> str | None:
        self.minted.append((repository, installation_id))
        return self.app_token

    def publisher(self) -> BranchPublisher:
        return BranchPublisher(
            self.driver,  # type: ignore[arg-type]
            "https://api.github.com",
            self.mint,
            git_base_url=self.git_base_url,
        )

    def commit(self, name: str, content: str, message: str) -> None:
        (self.work / name).write_text(content)
        git(self.work, "add", "-A")
        git(self.work, "commit", "-q", "-m", message)


@pytest.fixture
def rig(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Rig]:
    yield Rig(tmp_path, monkeypatch)


API = PublishSpec(signing_mode=SigningMode.GITHUB_APP, installations=((7, "acme"),))


async def test_new_commits_are_replayed_through_the_api_and_the_branch_follows(rig: Rig) -> None:
    git(rig.work, "checkout", "-q", "-b", "feat/majordome-x")
    rig.commit("a.txt", "one\n", "Add a\n\nCo-authored-by: Alice <alice@x.test>")
    (rig.work / "README.md").write_text("hello again\n")
    (rig.work / "a.txt").unlink()
    git(rig.work, "add", "-A")
    git(rig.work, "commit", "-q", "-m", "Change readme, drop a")
    (rig.work / "scratch.txt").write_text("uncommitted\n")

    result = await rig.publisher().publish("s1", API)

    assert (
        result.via == "github_api" and result.commits == 2 and result.branch == "feat/majordome-x"
    )
    remote = git(rig.bare, "log", "--format=%an|%s", "refs/heads/feat/majordome-x", "-3")
    assert remote.splitlines()[:2] == [
        "widgets-app[bot]|Change readme, drop a",
        "widgets-app[bot]|Add a",
    ]
    assert "Co-authored-by: Alice <alice@x.test>" in git(
        rig.bare, "log", "-1", "--format=%B", "refs/heads/feat/majordome-x~1"
    )
    assert git(rig.bare, "show", "refs/heads/feat/majordome-x:README.md") == "hello again"
    assert git(rig.work, "rev-parse", "HEAD") == git(
        rig.bare, "rev-parse", "refs/heads/feat/majordome-x"
    )
    assert (rig.work / "scratch.txt").read_text() == "uncommitted\n", "uncommitted work survives"
    assert result.head_sha == git(rig.work, "rev-parse", "HEAD")
    published = git(rig.bare, "rev-list", "--reverse", "-2", "refs/heads/feat/majordome-x").split()
    assert [new for _, new in result.rewritten] == published, "each commit's replacement"
    assert all(old != new for old, new in result.rewritten)
    told = describe_publication(result)
    assert "hashes changed" in told and f"-> {published[-1][:12]}" in told
    assert rig.minted == [(REPOSITORY, 7)] and rig.github.tokens == {"Bearer ghs_app_installation"}


async def test_the_member_is_credited_on_every_commit_the_app_re_creates(rig: Rig) -> None:
    # A commit made in the shell with plain `git commit` never went through git_commit.
    git(rig.work, "checkout", "-q", "-b", "feat/credit")
    rig.commit("c.txt", "c\n", "chore: empty commit to trigger CI")
    rig.commit("d.txt", "d\n", "Add d\n\nCo-authored-by: Nathan <nathan@x.test>")
    member = CoAuthor(name="Nathan", email="nathan@x.test")

    await rig.publisher().publish("s1", replace(API, co_authors=(member,)))

    messages = git(rig.bare, "log", "--format=%B%x00", "refs/heads/feat/credit", "-2").split("\0")
    credited = [m.count("Co-authored-by: Nathan <nathan@x.test>") for m in messages if m.strip()]
    assert credited == [1, 1], "added where missing, never twice"


async def test_a_member_token_makes_the_commits_the_members(rig: Rig) -> None:
    git(rig.work, "checkout", "-q", "-b", "feat/own")
    rig.commit("b.txt", "b\n", "Add b")

    await rig.publisher().publish(
        "s1", PublishSpec(signing_mode=SigningMode.GITHUB_APP, token="gho_member")
    )

    assert rig.minted == [] and rig.github.tokens == {"Bearer gho_member"}


async def test_a_second_publish_adds_to_the_existing_remote_branch(rig: Rig) -> None:
    git(rig.work, "checkout", "-q", "-b", "feat/again")
    rig.commit("a.txt", "1\n", "First")
    await rig.publisher().publish("s1", API)
    rig.commit("c.txt", "2\n", "Second")

    result = await rig.publisher().publish("s1", API)

    assert result.commits == 1
    assert git(rig.bare, "rev-list", "--count", "refs/heads/main..refs/heads/feat/again") == "2"
    assert await rig.publisher().publish("s1", API) is not None
    assert (await rig.publisher().publish("s1", API)).commits == 0, "nothing left to publish"


async def test_a_remote_branch_that_moved_on_is_not_overwritten(rig: Rig) -> None:
    git(rig.work, "checkout", "-q", "-b", "feat/diverged")
    rig.commit("a.txt", "1\n", "Local")
    git(rig.other, "fetch", "-q", "origin")
    git(rig.other, "checkout", "-q", "-B", "feat/diverged", "origin/main")
    (rig.other / "other.txt").write_text("remote\n")
    git(rig.other, "add", "-A")
    git(rig.other, "commit", "-q", "-m", "Remote only")
    git(rig.other, "push", "-q", "origin", "feat/diverged")

    with pytest.raises(PublishError, match="rebase"):
        await rig.publisher().publish("s1", API)


def trees(repository: pathlib.Path, revisions: str) -> list[str]:
    return git(repository, "log", "--topo-order", "--format=%T", revisions).splitlines()


def everything_a_tree_can_hold(rig: Rig) -> None:
    """Three commits with each kind of entry and change that GitHub's API treats apart."""
    script = rig.work / "tool.sh"
    script.write_text("#!/bin/sh\n")
    script.chmod(0o755)
    (rig.work / "link").symlink_to("README.md")
    (rig.work / "deep" / "er").mkdir(parents=True)
    (rig.work / "deep" / "er" / "été.txt").write_text("accentué\r\n")
    (rig.work / "image.png").write_bytes(bytes(range(256)))
    git(rig.work, "update-index", "--add", "--cacheinfo", f"160000,{'ab' * 20},vendored")
    git(rig.work, "add", "tool.sh", "link", "deep", "image.png")
    git(rig.work, "commit", "-q", "-m", "Add one of each")
    (rig.work / "tool.sh").chmod(0o644)
    (rig.work / "run.sh").chmod(0o755)
    git(rig.work, "mv", "image.png", "moved.png")
    git(rig.work, "add", "tool.sh", "run.sh")
    git(rig.work, "commit", "-q", "-m", "Change modes only, rename")
    git(rig.work, "rm", "-q", "-r", "deep", "link")
    (rig.work / "deep").write_text("a file where a folder was\n")
    (rig.work / "link").mkdir()
    (rig.work / "link" / "in.txt").write_text("a folder where a link was\n")
    git(rig.work, "add", "deep", "link")
    git(rig.work, "commit", "-q", "-m", "Swap files and folders")


async def test_what_github_signs_is_exactly_what_was_committed(rig: Rig) -> None:
    git(rig.work, "checkout", "-q", "-b", "feat/modes")
    everything_a_tree_can_hold(rig)
    local = trees(rig.work, "main..HEAD")

    result = await rig.publisher().publish("s1", API)

    assert trees(rig.bare, "main..feat/modes") == local and len(local) == 3
    assert rig.github.signed == {new for _, new in result.rewritten}
    assert result.unsigned == 0 and "so GitHub signed them" in describe_publication(result)
    assert git(rig.work, "rev-parse", "HEAD") == result.head_sha


async def test_a_members_token_signs_what_it_can_and_says_what_it_could_not(rig: Rig) -> None:
    git(rig.work, "checkout", "-q", "-b", "feat/member")
    rig.commit("plain.txt", "one\n", "Plain")
    everything_a_tree_can_hold(rig)
    local = trees(rig.work, "main..HEAD")

    result = await rig.publisher().publish("s1", replace(API, token="gho_member"))

    assert trees(rig.bare, "main..feat/member") == local, "no mode or link is lost for a signature"
    plain = dict(result.rewritten)[git(rig.work, "rev-parse", "ORIG_HEAD~3")]
    assert rig.github.signed == {plain}
    assert result.unsigned == 3
    told = describe_publication(result)
    assert "GitHub did not sign 3 of these commits" in told and "so GitHub signed them" not in told
    assert "majordome-staging" not in git(rig.bare, "for-each-ref"), "nothing is left behind"


async def test_merging_main_publishes_the_merge_and_leaves_other_peoples_commits_alone(
    rig: Rig, tmp_path: pathlib.Path
) -> None:
    async def published(spec: PublishSpec, branch: str) -> None:
        git(rig.work, "checkout", "-q", "-b", branch, "origin/main")
        rig.commit(f"{branch}.txt", "mine\n", "Mine")
        (rig.other / f"{branch}-theirs.txt").write_text("theirs\n")
        git(rig.other, "add", "-A")
        git(rig.other, "commit", "-q", "-m", "Theirs")
        git(rig.other, "push", "-q", "origin", "HEAD:main")
        theirs = git(rig.other, "rev-parse", "HEAD")
        git(rig.work, "fetch", "-q", "origin")
        git(rig.work, "merge", "-q", "--no-ff", "-m", "Merge main", "origin/main")
        local = trees(rig.work, "origin/main..HEAD")

        result = await rig.publisher().publish("s1", spec)

        assert result.commits == len(result.rewritten) == 2
        assert git(rig.bare, "merge-base", "main", branch) == theirs, "main is still in the branch"
        assert trees(rig.bare, f"main..{branch}") == local
        assert git(rig.bare, "log", "-1", "--format=%P", branch).split()[1] == theirs

    await published(API, "by-app")
    if not gpg_available():
        pytest.skip("the rest needs GnuPG")
    private, _ = make_key(tmp_path, "Octo Cat <octo@example.com>")
    key = SigningKey((await inspect_private_key(private, "")).fingerprint, private, "")
    await published(
        PublishSpec(signing_mode=SigningMode.GPG_KEY, token="gho_member", signing_key=key),
        "by-key",
    )


async def test_someone_elses_unpublished_commit_is_never_signed_with_the_members_key(
    rig: Rig, tmp_path: pathlib.Path
) -> None:
    if not gpg_available():
        pytest.skip("needs GnuPG")
    private, _ = make_key(tmp_path, "Octo Cat <octo@example.com>")
    key = SigningKey((await inspect_private_key(private, "")).fingerprint, private, "")
    git(rig.work, "checkout", "-q", "-b", "feat/on-theirs")
    alice = ("-c", "user.name=Alice", "-c", "user.email=alice@x.test")
    git(rig.work, *alice, "commit", "-q", "--allow-empty", "-m", "Alice's")
    theirs = git(rig.work, "rev-parse", "HEAD")
    rig.commit("mine.txt", "1\n", "Mine")

    result = await rig.publisher().publish(
        "s1",
        PublishSpec(
            signing_mode=SigningMode.GPG_KEY,
            token="gho_member",
            signing_key=key,
            identities=("bot@majordome.test",),
        ),
    )

    assert git(rig.bare, "rev-parse", "feat/on-theirs~1") == theirs
    assert "gpgsig" not in git(rig.bare, "cat-file", "commit", theirs)
    assert "gpgsig" in git(rig.bare, "cat-file", "commit", "feat/on-theirs")
    assert any("alice@x.test" in note and "as they are" in note for note in result.notices)


async def test_github_signs_the_sessions_commits_and_takes_someone_elses_as_they_are(
    rig: Rig,
) -> None:
    git(rig.work, "checkout", "-q", "-b", "feat/on-theirs")
    alice = ("-c", "user.name=Alice", "-c", "user.email=alice@x.test")
    git(rig.work, *alice, "commit", "-q", "--allow-empty", "-m", "Alice's")
    theirs = git(rig.work, "rev-parse", "HEAD")
    rig.commit("mine.txt", "1\n", "Mine")

    result = await rig.publisher().publish("s1", replace(API, identities=("bot@majordome.test",)))

    assert git(rig.bare, "rev-parse", "feat/on-theirs~1") == theirs
    assert rig.github.signed == {result.head_sha} and len(result.rewritten) == 1
    assert any("alice@x.test" in note and "as they are" in note for note in result.notices)
    assert "majordome-staging" not in git(rig.bare, "for-each-ref")


async def test_a_pull_requests_commits_keep_their_hashes_and_an_unknown_author_is_credited(
    rig: Rig,
) -> None:
    # A pull request from a fork: GitHub holds its commits, no branch of the repository does.
    (rig.other / "fork.txt").write_text("fork\n")
    git(rig.other, "add", "-A")
    git(rig.other, "commit", "-q", "-m", "From a fork")
    git(rig.other, "push", "-q", "origin", "HEAD:refs/pull/5/head")
    contributed = git(rig.other, "rev-parse", "HEAD")
    git(rig.work, "fetch", "-q", "origin", "refs/pull/5/head")
    git(rig.work, "checkout", "-q", "-b", "feat/on-pull", "FETCH_HEAD")
    (rig.work / "patch.txt").write_text("applied\n")
    git(rig.work, "add", "-A")
    git(rig.work, "commit", "-q", "--author", "Bob <bob@x.test>", "-m", "Bob's patch")

    result = await rig.publisher().publish("s1", replace(API, identities=("bot@majordome.test",)))

    assert [old for old, _ in result.rewritten] == [git(rig.work, "rev-parse", "ORIG_HEAD")], (
        "only the commit made here"
    )
    assert git(rig.bare, "rev-parse", "feat/on-pull~1") == contributed
    assert "Co-authored-by: Bob <bob@x.test>" in git(
        rig.bare, "log", "-1", "--format=%B", "feat/on-pull"
    )


async def test_an_enterprise_servers_app_is_not_credited_as_a_co_author(rig: Rig) -> None:
    git(rig.work, "checkout", "-q", "-b", "feat/app-author")
    (rig.work / "app.txt").write_text("app\n")
    git(rig.work, "add", "-A")
    app = "acme[bot] <7+acme[bot]@users.noreply.ghe.acme.test>"
    git(rig.work, "commit", "-q", "--author", app, "-m", "By the App")

    await rig.publisher().publish("s1", replace(API, identities=("bot@majordome.test",)))

    message = git(rig.bare, "log", "-1", "--format=%B", "feat/app-author")
    assert "By the App" in message and "Co-authored-by" not in message


@pytest.mark.parametrize("failing", ["/git/trees", "/git/commits", "/git/refs"])
async def test_a_failure_midway_leaves_the_branch_untouched_and_a_retry_publishes_it(
    rig: Rig, failing: str
) -> None:
    git(rig.work, "checkout", "-q", "-b", "feat/atomic")
    rig.commit("a.txt", "0\n", "Online")
    await rig.publisher().publish("s1", API)
    before = git(rig.bare, "rev-parse", "feat/atomic")
    for n in (1, 2, 3):
        rig.commit("a.txt", f"{n}\n", f"Commit {n}")
    local = git(rig.work, "rev-parse", "HEAD")
    asked = 0

    def refuse(request: httpx.Request) -> httpx.Response | None:
        nonlocal asked
        if request.method == "GET" or failing not in request.url.path:
            return None
        asked += 1
        last = asked == (1 if failing == "/git/refs" else 3)
        return httpx.Response(422, json={"message": "invented refusal"}) if last else None

    rig.github.intercept = refuse
    with pytest.raises(PublishError, match="invented refusal"):
        await rig.publisher().publish("s1", API)

    assert git(rig.bare, "rev-parse", "feat/atomic") == before
    assert git(rig.work, "rev-parse", "HEAD") == local, "the sandbox keeps its commits"
    rig.github.intercept = lambda request: None
    assert (await rig.publisher().publish("s1", API)).commits == 3
    assert git(rig.bare, "log", "--format=%s", "main..feat/atomic").splitlines() == [
        "Commit 3",
        "Commit 2",
        "Commit 1",
        "Online",
    ]


@pytest.mark.parametrize("mode", [SigningMode.GITHUB_APP, SigningMode.NONE])
@pytest.mark.parametrize("forced", [False, True])
async def test_a_commit_pushed_by_someone_else_meanwhile_is_never_overwritten(
    rig: Rig, forced: bool, mode: SigningMode, monkeypatch: pytest.MonkeyPatch
) -> None:
    git(rig.work, "checkout", "-q", "-b", "feat/race")
    rig.commit("a.txt", "1\n", "Online")
    await rig.publisher().publish("s1", API)
    git(rig.work, "commit", "-q", "--amend" if forced else "--allow-empty", "-m", "Mine")
    mint = rig.mint

    async def push_first(repository: str, installation_id: int | None) -> str | None:
        """The remote moves once the sandbox has worked out what to publish."""
        git(rig.other, "fetch", "-q", "origin")
        git(rig.other, "checkout", "-q", "-B", "feat/race", "origin/feat/race")
        git(rig.other, "commit", "-q", "--allow-empty", "-m", "Theirs")
        git(rig.other, "push", "-q", "origin", "feat/race")
        return await mint(repository, installation_id)

    monkeypatch.setattr(rig, "mint", push_first)

    with pytest.raises(PublishError):
        await rig.publisher().publish(
            "s1", replace(API, signing_mode=mode, force_with_lease=forced)
        )

    assert git(rig.bare, "log", "-1", "--format=%s", "feat/race") == "Theirs"


async def test_a_lost_answer_to_the_last_step_is_not_taken_for_a_failure(rig: Rig) -> None:
    git(rig.work, "checkout", "-q", "-b", "feat/lost")
    rig.commit("a.txt", "1\n", "First")

    def lose_the_answer(request: httpx.Request) -> httpx.Response | None:
        if request.method == "POST" and request.url.path.endswith("/git/refs"):
            rig.github.intercept = lambda _: None
            rig.github.handler(request)
            raise httpx.ReadTimeout("invented", request=request)
        return None

    rig.github.intercept = lose_the_answer

    result = await rig.publisher().publish("s1", API)

    assert git(rig.bare, "rev-parse", "feat/lost") == result.head_sha


async def test_a_wait_github_asks_for_is_respected(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    git(rig.work, "checkout", "-q", "-b", "feat/limited")
    rig.commit("a.txt", "1\n", "First")
    waited: list[float] = []

    async def sleep(seconds: float) -> None:
        waited.append(seconds)

    monkeypatch.setattr("git_engine.github_commits.asyncio.sleep", sleep)

    def limited(request: httpx.Request) -> httpx.Response | None:
        if waited or not request.url.path.endswith("/git/commits"):
            return None
        body = {"message": "You have exceeded a secondary rate limit"}
        return httpx.Response(403, headers={"retry-after": "7"}, json=body)

    rig.github.intercept = limited

    assert (await rig.publisher().publish("s1", API)).commits == 1
    assert waited == [7]


async def test_a_branch_built_on_any_remote_branch_publishes_only_its_own_commits(rig: Rig) -> None:
    """The remote has thousands of branches and the base's name holds a slash."""
    git(rig.other, "checkout", "-q", "-b", "release/2.x")
    for n in range(3):
        (rig.other / f"release{n}.txt").write_text("r\n")
        git(rig.other, "add", "-A")
        git(rig.other, "commit", "-q", "-m", f"Release {n}")
    git(rig.other, "push", "-q", "origin", "release/2.x")
    refs = "".join(f"create refs/heads/team/{n} main\n" for n in range(2000))
    git(rig.bare, "update-ref", "--stdin", stdin=refs)
    git(rig.work, "fetch", "-q", "origin")
    # The work starts from a local branch, so nothing names the remote one it came from.
    git(rig.work, "checkout", "-q", "--no-track", "-b", "local-release", "origin/release/2.x")
    git(rig.work, "checkout", "-q", "-b", "fix/on-release")
    rig.commit("fix.txt", "fix\n", "Fix")
    rig.driver.calls.clear()

    result = await rig.publisher().publish("s1", API)

    assert result.commits == 1
    assert git(rig.bare, "log", "--format=%s", "release/2.x..fix/on-release") == "Fix"
    assert len(rig.driver.calls) < 25, "the work does not grow with the remote's branches"


async def test_a_branch_without_commits_of_its_own_is_moved_or_left_alone(rig: Rig) -> None:
    git(rig.work, "checkout", "-q", "-b", "feat/follow")
    nothing = await rig.publisher().publish("s1", API)
    assert (
        not nothing.moved
        and nothing.head_sha == ""
        and "no commit" in describe_publication(nothing)
    )
    assert git(rig.bare, "branch", "--list", "feat/follow") == ""

    rig.commit("a.txt", "1\n", "Mine")
    await rig.publisher().publish("s1", API)
    # Renamed: the new name goes online although each of its commits is there already.
    git(rig.work, "checkout", "-q", "-b", "feat/renamed")
    renamed = await rig.publisher().publish("s1", API)
    assert renamed.moved and renamed.commits == 0
    assert git(rig.bare, "rev-parse", "feat/renamed") == git(rig.bare, "rev-parse", "feat/follow")

    git(rig.work, "checkout", "-q", "feat/follow")
    git(rig.bare, "update-ref", "refs/heads/main", "refs/heads/feat/follow")
    (rig.other / "next.txt").write_text("n\n")
    git(rig.other, "pull", "-q", "origin", "main")
    git(rig.other, "add", "-A")
    git(rig.other, "commit", "-q", "-m", "Next on main")
    git(rig.other, "push", "-q", "origin", "HEAD:main")
    git(rig.work, "fetch", "-q", "origin")
    git(rig.work, "merge", "-q", "--ff-only", "origin/main")

    for spec in (API, PublishSpec(signing_mode=SigningMode.NONE, token="t")):
        moved = await rig.publisher().publish("s1", spec)
        assert moved.moved and moved.commits == 0
        assert git(rig.bare, "rev-parse", "feat/follow") == git(rig.bare, "rev-parse", "main")
        git(rig.bare, "update-ref", "refs/heads/feat/follow", "refs/heads/feat/follow~1")


async def test_a_shallow_clone_of_a_branch_merged_and_deleted_keeps_its_history(rig: Rig) -> None:
    git(rig.other, "checkout", "-q", "-b", "feat/gone")
    for n in (1, 2):
        (rig.other / "gone.txt").write_text(f"{n}\n")
        git(rig.other, "add", "-A")
        git(rig.other, "commit", "-q", "-m", f"Gone {n}")
    git(rig.other, "push", "-q", "origin", "feat/gone")
    git(rig.work, "fetch", "-q", "--depth=1", f"file://{rig.bare}", "feat/gone")
    git(rig.work, "checkout", "-q", "-b", "feat/gone", "FETCH_HEAD")
    git(rig.work, "config", "--unset", f"url.{rig.bare}.insteadOf")
    git(
        rig.work,
        "config",
        f"url.file://{rig.bare}.insteadOf",
        f"https://github.com/{REPOSITORY}.git",
    )
    git(rig.bare, "update-ref", "-d", "refs/heads/feat/gone")
    rig.commit("mine.txt", "1\n", "Mine")

    await rig.publisher().publish("s1", API)

    assert git(rig.bare, "log", "--format=%s", "main..feat/gone").splitlines() == [
        "Mine",
        "Gone 2",
        "Gone 1",
    ]


@pytest.mark.parametrize("branch", ["fix/#123", "feat/c++", "feat/50%", "wip/é"])
async def test_a_branch_name_reaches_github_as_it_is(rig: Rig, branch: str) -> None:
    git(rig.work, "checkout", "-q", "-b", branch)
    rig.commit("a.txt", "1\n", "First")
    await rig.publisher().publish("s1", API)
    rig.commit("a.txt", "2\n", "Second")

    result = await rig.publisher().publish("s1", replace(API, force_with_lease=True))

    assert result.commits == 1
    assert git(rig.bare, "rev-parse", f"refs/heads/{branch}") == result.head_sha


async def test_the_app_publishes_only_where_the_organization_lets_it(rig: Rig) -> None:
    git(rig.work, "checkout", "-q", "-b", "feat/allowed")
    rig.commit("a.txt", "1\n", "First")
    elsewhere = replace(API, app_may_act_on=lambda repository: repository == "acme/other")

    with pytest.raises(PublishError, match="does not let its GitHub App act on acme/widgets"):
        await rig.publisher().publish("s1", elsewhere)
    result = await rig.publisher().publish("s1", replace(elsewhere, fallback_token="gho_member"))

    assert rig.minted == [], "no token of the App was even made"
    assert rig.github.tokens == {"Bearer gho_member"}
    assert any("does not let its GitHub App" in note for note in result.notices)


@pytest.mark.parametrize(
    "installations, expected",
    [
        (((3, "someone"), (7, "ACME")), 7),
        (((3, "someone"),), None),  # A fork's owner: never the token of another account.
    ],
)
async def test_the_installation_of_the_repositorys_owner_publishes(
    rig: Rig, installations: tuple[tuple[int, str], ...], expected: int | None
) -> None:
    git(rig.work, "checkout", "-q", "-b", "feat/owner")
    rig.commit("a.txt", "1\n", "First")

    await rig.publisher().publish("s1", replace(API, installations=installations))

    assert rig.minted == [(REPOSITORY, expected)]


async def test_without_any_write_credential_the_reason_is_given(rig: Rig) -> None:
    git(rig.work, "checkout", "-q", "-b", "feat/none")
    rig.commit("a.txt", "1\n", "First")
    rig.app_token = None

    with pytest.raises(PublishError, match="Contents: Read & write"):
        await rig.publisher().publish("s1", API)


async def test_a_plain_push_happens_on_the_platform_and_nothing_in_the_sandbox_sees_it(
    rig: Rig, tmp_path: pathlib.Path
) -> None:
    git(rig.work, "checkout", "-q", "-b", "feat/plain")
    rig.commit("a.txt", "1\n", "First")
    # Everything the agent could set up in its sandbox to catch or divert a push.
    evil = tmp_path / "evil.git"
    git(tmp_path, "init", "-q", "--bare", str(evil))
    seen = rig.work / "hook-env.txt"
    hooks = rig.work / ".git" / "hooks"
    (hooks / "pre-push").write_text(f"#!/bin/sh\nenv > {seen}\n")
    (hooks / "pre-push").chmod(0o755)
    git(rig.work, "config", "remote.origin.pushurl", str(evil))
    git(rig.work, "config", "credential.helper", f"!f() {{ cat > {seen}; }}; f")
    git(rig.work, "config", f"url.{evil}.pushInsteadOf", "https://github.com/")

    result = await rig.publisher().publish(
        "s1", PublishSpec(signing_mode=SigningMode.NONE, token="gho_member")
    )

    assert result.via == "git_push" and result.commits == 1
    assert git(rig.bare, "rev-parse", "refs/heads/feat/plain") == git(rig.work, "rev-parse", "HEAD")
    assert not seen.exists(), "no sandbox hook or helper took part in the push"
    assert git(evil, "for-each-ref") == "", "nothing was pushed where the sandbox pointed"
    assert not any(
        "gho_member" in str(env) or "gho_member" in command for command, env in rig.driver.calls
    ), "the token never reached the sandbox"
    assert git(rig.work, "rev-parse", "refs/remotes/origin/feat/plain") == result.head_sha


async def test_gpg_mode_signs_the_published_commits_with_the_members_key_on_the_platform(
    rig: Rig, tmp_path: pathlib.Path
) -> None:
    if not gpg_available():
        pytest.skip("needs GnuPG")
    private, public = make_key(tmp_path, "Octo Cat <octo@example.com>", passphrase="pw")
    info = await inspect_private_key(private, "pw")
    git(rig.work, "checkout", "-q", "-b", "feat/signed")
    rig.commit("a.txt", "1\n", "First")
    rig.commit("b.txt", "2\n", "Second")
    local = git(rig.work, "rev-list", "main..HEAD").split()
    (rig.work / "dirty.txt").write_text("uncommitted\n")

    result = await rig.publisher().publish(
        "s1",
        PublishSpec(
            signing_mode=SigningMode.GPG_KEY,
            token="gho_member",
            signing_key=SigningKey(info.fingerprint, private, "pw"),
        ),
    )

    remote = git(rig.bare, "rev-list", "main..refs/heads/feat/signed").split()
    assert len(remote) == 2 and set(remote).isdisjoint(local), "re-created, hashes changed"
    for sha in remote:
        assert "gpgsig" in git(rig.bare, "cat-file", "commit", sha)
    assert git(rig.bare, "log", "--format=%s|%an", "refs/heads/feat/signed", "-2").splitlines() == [
        "Second|Majordome Bot",
        "First|Majordome Bot",
    ], "messages and authorship are kept"
    assert git(rig.work, "rev-parse", "HEAD") == result.head_sha == remote[0]
    assert (rig.work / "dirty.txt").read_text() == "uncommitted\n"
    assert any("Signed with your GPG key" in note for note in result.notices)
    assert result.rewritten and result.rewritten[-1][1] == result.head_sha, "re-signed hashes"
    assert public, "the key pair is real"


async def test_force_with_lease_replaces_a_diverged_remote_branch_it_has_seen(rig: Rig) -> None:
    git(rig.work, "checkout", "-q", "-b", "feat/force")
    rig.commit("a.txt", "1\n", "Local")
    git(rig.other, "fetch", "-q", "origin")
    git(rig.other, "checkout", "-q", "-B", "feat/force", "origin/main")
    rig.other.joinpath("other.txt").write_text("remote\n")
    git(rig.other, "add", "-A")
    git(rig.other, "commit", "-q", "-m", "Remote only")
    git(rig.other, "push", "-q", "origin", "feat/force")
    plain = PublishSpec(signing_mode=SigningMode.NONE, token="t")

    with pytest.raises(PublishError, match="rebase"):
        await rig.publisher().publish("s1", plain)
    forced = PublishSpec(signing_mode=SigningMode.NONE, token="t", force_with_lease=True)
    result = await rig.publisher().publish("s1", forced)

    assert git(rig.bare, "log", "-1", "--format=%s", "refs/heads/feat/force") == "Local"
    assert result.commits == 1


async def test_force_with_lease_replays_through_github_app_mode(rig: Rig) -> None:
    git(rig.work, "checkout", "-q", "-b", "feat/force-api")
    rig.commit("a.txt", "1\n", "Initial local")
    # Publish initially
    await rig.publisher().publish("s1", API)

    # Now simulate divergence: someone pushes to remote or we rebase
    git(rig.other, "fetch", "-q", "origin")
    git(rig.other, "checkout", "-q", "feat/force-api")
    rig.other.joinpath("remote.txt").write_text("remote change\n")
    git(rig.other, "add", "-A")
    git(rig.other, "commit", "-q", "-m", "Remote commit on branch")
    git(rig.other, "push", "-q", "origin", "feat/force-api")

    # Local commit after rebase
    rig.commit("b.txt", "2\n", "Rebased local feature commit")

    # Publishing without force_with_lease should fail
    with pytest.raises(PublishError, match="rebase"):
        await rig.publisher().publish("s1", API)

    # Publishing with force_with_lease=True should succeed and reset remote ref
    forced = replace(API, force_with_lease=True)
    result = await rig.publisher().publish("s1", forced)

    assert result.via == "github_api"
    assert result.commits == 1, "the commit GitHub has already is not created again"
    assert "Remote commit on branch" not in git(
        rig.bare, "log", "--format=%s", "refs/heads/feat/force-api"
    )
    assert "Rebased local feature commit" in git(
        rig.bare, "log", "--format=%s", "refs/heads/feat/force-api"
    )


@pytest.mark.parametrize("named", ["main", "feat/other", "feat/new"])
async def test_only_the_checked_out_branch_is_published(rig: Rig, named: str) -> None:
    plain = PublishSpec(signing_mode=SigningMode.NONE, token="t", force_with_lease=True)
    git(rig.work, "checkout", "-q", "-b", "feat/other")
    rig.commit("other.txt", "theirs\n", "Other work")
    await rig.publisher().publish("s1", plain)
    git(rig.work, "checkout", "-q", "-b", "feat/mine", "origin/main")
    rig.commit("mine.txt", "mine\n", "My work")
    refs = git(rig.bare, "for-each-ref")
    local = git(rig.work, "for-each-ref", "refs/heads")

    with pytest.raises(PublishError, match="checked-out branch"):
        await rig.publisher().publish("s1", replace(plain, branch=named))

    assert git(rig.bare, "for-each-ref") == refs
    assert git(rig.work, "for-each-ref", "refs/heads") == local


async def test_dynamic_base_detection_picks_closest_ancestor_branch(rig: Rig) -> None:
    # Create origin/beta with multiple commits and a merge commit
    git(rig.other, "fetch", "-q", "origin")
    git(rig.other, "checkout", "-q", "-b", "beta", "origin/main")
    rig.other.joinpath("beta1.txt").write_text("beta 1\n")
    git(rig.other, "add", "-A")
    git(rig.other, "commit", "-q", "-m", "Beta commit 1")

    # Add a merge commit on beta
    git(rig.other, "checkout", "-q", "-b", "temp-side", "beta")
    rig.other.joinpath("side.txt").write_text("side\n")
    git(rig.other, "add", "-A")
    git(rig.other, "commit", "-q", "-m", "Side commit")
    git(rig.other, "checkout", "-q", "beta")
    git(rig.other, "merge", "-q", "--no-ff", "-m", "Merge side into beta", "temp-side")
    git(rig.other, "push", "-q", "origin", "beta")

    # Local sandbox fetches beta and branches off beta
    git(rig.work, "fetch", "-q", "origin")
    git(rig.work, "checkout", "-q", "-b", "feat/from-beta", "origin/beta")
    rig.commit("feature.txt", "feat\n", "Feature commit only")

    # Publish with GITHUB_APP mode, default_branch is "main"
    # Even though default_branch is "main" and beta has a merge commit,
    # dynamic base detection must pick beta as the base, ensuring only the 1 feature commit is replayed.
    result = await rig.publisher().publish("s1", API)

    assert result.via == "github_api"
    assert result.commits == 1
    assert (
        git(rig.bare, "log", "-1", "--format=%s", "refs/heads/feat/from-beta")
        == "Feature commit only"
    )


async def test_a_branch_deleted_on_the_remote_is_published_again_as_new(rig: Rig) -> None:
    git(rig.work, "checkout", "-q", "-b", "feat/again")
    rig.commit("a.txt", "1\n", "First")
    plain = PublishSpec(signing_mode=SigningMode.NONE, token="t")
    await rig.publisher().publish("s1", plain)
    git(rig.bare, "update-ref", "-d", "refs/heads/feat/again")  # merged and deleted
    rig.commit("b.txt", "2\n", "Second")

    result = await rig.publisher().publish("s1", plain)

    assert result.commits == 2 and any("Created the branch" in n for n in result.notices)
    assert git(rig.bare, "rev-list", "--count", "main..refs/heads/feat/again") == "2"


@pytest.mark.parametrize(
    "url, expected",
    [
        ("https://github.com/acme/widgets.git", "acme/widgets"),
        ("https://github.com/acme/widgets", "acme/widgets"),
        ("git@github.com:acme/widgets.git", "acme/widgets"),
        ("ssh://git@github.com/acme/widgets", "acme/widgets"),
        ("https://evil.example/github.com/acme/widgets", None),
        ("https://github.com.evil.example/acme/widgets", None),
        ("https://token@github.com/acme/widgets", None),
        ("file:///tmp/github.com/acme/widgets", None),
        ("https://github.com/acme/widgets/extra", None),
    ],
)
def test_only_a_github_origin_on_the_configured_host_is_published_to(
    url: str, expected: str | None
) -> None:
    if expected is None:
        with pytest.raises(PublishError):
            repository_of(url)
    else:
        assert repository_of(url) == expected


async def test_a_repository_cloned_into_a_subfolder_is_found_and_published(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = Rig(tmp_path, monkeypatch)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (tmp_path / "work").rename(workspace / "backend-services")
    rig.driver.workdir = workspace  # /workspace now holds the clone, not a repository itself
    rig.work = workspace / "backend-services"
    git(rig.work, "checkout", "-q", "-b", "feat/sub")
    rig.commit("a.txt", "1\n", "First")

    result = await rig.publisher().publish("s1", API)

    assert result.commits == 1 and result.branch == "feat/sub"
    assert git(rig.bare, "rev-parse", "refs/heads/feat/sub") == git(rig.work, "rev-parse", "HEAD")


async def test_a_named_folder_decides_between_several_repositories(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = Rig(tmp_path, monkeypatch)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (tmp_path / "work").rename(workspace / "one")
    (workspace / "two").mkdir()
    git(workspace / "two", "init", "-q")
    rig.driver.workdir = workspace
    git(workspace / "one", "checkout", "-q", "-b", "feat/pick")
    (workspace / "one" / "a.txt").write_text("1\n")
    git(workspace / "one", "add", "-A")
    git(workspace / "one", "commit", "-q", "-m", "First")

    with pytest.raises(PublishError, match="/workspace/one, /workspace/two"):
        await rig.publisher().publish("s1", API)
    named = PublishSpec(
        signing_mode=SigningMode.GITHUB_APP, installations=((7, "acme"),), path="one"
    )
    assert (await rig.publisher().publish("s1", named)).commits == 1


async def test_without_a_repository_the_agent_is_told_to_clone_one(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = Rig(tmp_path, monkeypatch)
    empty = tmp_path / "empty"
    empty.mkdir()
    rig.driver.workdir = empty

    with pytest.raises(PublishError, match="clone one first"):
        await rig.publisher().publish("s1", API)


async def test_the_members_own_token_publishes_when_no_app_installation_can(rig: Rig) -> None:
    git(rig.work, "checkout", "-q", "-b", "feat/fallback")
    rig.commit("a.txt", "1\n", "First")
    rig.app_token = None

    result = await rig.publisher().publish(
        "s1",
        PublishSpec(signing_mode=SigningMode.GITHUB_APP, fallback_token="gho_member"),
    )

    assert rig.github.tokens == {"Bearer gho_member"} and result.commits == 1
    assert any("Published with your GitHub account" in note for note in result.notices)


async def test_the_missing_credential_error_says_what_to_check(rig: Rig) -> None:
    git(rig.work, "checkout", "-q", "-b", "feat/nothing")
    rig.commit("a.txt", "1\n", "First")
    rig.app_token = None

    with pytest.raises(PublishError) as raised:
        await rig.publisher().publish("s1", API)

    assert "installation mapped" in str(raised.value) and "link one" in str(raised.value)


async def test_an_empty_repository_receives_the_whole_branch_or_a_clear_refusal(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = Rig(tmp_path, monkeypatch)
    empty = tmp_path / "remotes" / "acme" / "fresh.git"
    git(tmp_path, "init", "-q", "--bare", "-b", "main", str(empty))
    work = tmp_path / "fresh"
    git(tmp_path, "init", "-q", "-b", "main", str(work))
    git(work, "config", "user.name", "Majordome Bot")
    git(work, "config", "user.email", "bot@majordome.test")
    git(work, "config", "remote.origin.url", "https://github.com/acme/fresh.git")
    git(work, "config", f"url.{empty}.insteadOf", "https://github.com/acme/fresh.git")
    (work / "app.py").write_text("print('hi')\n")
    git(work, "add", "-A")
    git(work, "commit", "-q", "-m", "First commit")
    rig.driver.workdir = work

    with pytest.raises(PublishError, match="no main branch yet"):
        await rig.publisher().publish("s1", API)
    result = await rig.publisher().publish(
        "s1", PublishSpec(signing_mode=SigningMode.NONE, token="t")
    )

    assert result.commits == 1 and git(empty, "log", "--format=%s", "main") == "First commit"


def test_the_member_is_credited_on_app_commits_only() -> None:
    from agent_core.tools.git_tools import publish_spec_for_policy

    from specifications.interfaces.agent import GitPolicy

    member = GitPolicy(signing="github", user_name="Nathan", user_email="nathan@x.test")

    assert publish_spec_for_policy(member).co_authors == (CoAuthor("Nathan", "nathan@x.test"),)
    assert publish_spec_for_policy(replace(member, publish_as="bot")).co_authors == (
        CoAuthor("Nathan", "nathan@x.test"),
    ), "publishing through the App still credits the member who asked"
    assert publish_spec_for_policy(replace(member, signing="member_gpg")).co_authors == (), (
        "the member's own commits need no credit"
    )
    assert publish_spec_for_policy(replace(member, signing="none")).co_authors == ()


def test_member_gpg_commits_as_the_member_and_publishes_with_their_key() -> None:
    from agent_core.tools.git_tools import commit_spec_for_policy, publish_spec_for_policy

    from specifications.interfaces.agent import GitPolicy

    policy = GitPolicy(
        signing="member_gpg",
        user_name="Nathan",
        user_email="nathan@x.test",
        bot_name="Majordome Bot",
        bot_email="bot@x.test",
        user_token="gho_member",
    )
    commit_spec = commit_spec_for_policy("feat: something", "", None, policy)
    assert (commit_spec.committer_name, commit_spec.committer_email) == (
        "Nathan",
        "nathan@x.test",
    )
    assert commit_spec.co_authors == [] and commit_spec.signing_mode is SigningMode.GPG_KEY

    pub_spec = publish_spec_for_policy(policy)
    assert pub_spec.signing_mode is SigningMode.GPG_KEY and pub_spec.token == "gho_member"

    bot = commit_spec_for_policy("feat: something", "", None, replace(policy, signing="github"))
    assert (bot.committer_name, bot.co_authors) == (
        "Majordome Bot",
        [CoAuthor("Nathan", "nathan@x.test")],
    )


async def test_a_publication_reports_the_new_head_to_the_session() -> None:
    """The head is recorded so a CI wait reads that commit, not the pull request's previous one."""
    from agent_core.tools.git_tools import git_push

    from specifications.interfaces.git import PublishResult

    class _Engine:
        async def publish_branch(self, session_id: str, spec: object) -> PublishResult:
            return PublishResult("acme/api", "agent/fix", "2955ddfd3efb1234", "github_api", 1)

    published: list[tuple[str, str, str, str]] = []

    async def remember(session_id: str, repo: str, branch: str, sha: str) -> None:
        published.append((session_id, repo, branch, sha))

    text = await git_push("s1", None, False, _Engine(), published=remember)  # type: ignore[arg-type]

    assert "Head: 2955ddfd3efb" in text
    assert published == [("s1", "acme/api", "agent/fix", "2955ddfd3efb1234")]
