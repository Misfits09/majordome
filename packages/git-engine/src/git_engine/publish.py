"""Publishing a branch from a sandbox: the one place that holds write credentials.

The sandbox holds no credential. It only works out what to publish (with plain git, its fetches
going through the read-only git gateway) and packs the branch's new commits, those no remote
branch has, into a bundle. The platform imports that bundle into a throwaway repository
(``host_repo.HostRepository``) and, by ``PublishSpec.signing_mode``:

* ``GITHUB_APP``: creates the commits again through GitHub's API (``github_commits``), which signs
  them, then moves the branch once;
* ``GPG_KEY`` with a key: re-creates them signed with the member's key, then pushes;
* otherwise: pushes them as they are.

Other people's commits are neither re-created nor signed: they keep their hashes, so a branch
that merged another still contains it.

When the published commits differ from the sandbox's (re-created), the sandbox's branch is moved
onto them, keeping uncommitted work. Nothing the agent can configure in the sandbox (hooks,
credential helpers, push URLs, ``insteadOf``) takes part in the push.
"""

from __future__ import annotations

import re
import shlex
import uuid
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, replace
from urllib.parse import urlparse

from sandbox_driver.blobs import BlobTooLargeError, read_bytes
from sandbox_driver.workspace import RepositoryNotFoundError, resolve_repository_dir

from git_engine.github_commits import GitHubCommits, NewCommit, PublishError
from git_engine.host_repo import HostGitError, HostRepository
from git_engine.trailers import format_commit_message
from specifications.interfaces.git import (
    PublishResult,
    PublishSpec,
    SigningMode,
    is_valid_branch,
)
from specifications.interfaces.git_host import FORGE_LABELS, github_web_url
from specifications.interfaces.sandbox import ExecResult, SandboxDriverProtocol

__all__ = [
    "AppTokenMinter",
    "BranchPublisher",
    "OtherForge",
    "PublishError",
    "github_write_credential",
    "installation_on",
    "repository_of",
]

SANDBOX_TIMEOUT_SECONDS = 300
MAX_BUNDLE_BYTES = 200 * 1024 * 1024
MAX_NAMED_PEOPLE = 3
_SLUG_PART = r"[A-Za-z0-9][A-Za-z0-9_.-]{0,99}"
_PATH = re.compile(rf"^/?({_SLUG_PART})/({_SLUG_PART}?)(?:\.git)?/?$")
_NESTED_PATH = re.compile(rf"^/?({_SLUG_PART}(?:/{_SLUG_PART})*)/({_SLUG_PART}?)(?:\.git)?/?$")

AppTokenMinter = Callable[[str, int | None], Awaitable[str | None]]


# What git prints when the platform's gateway (or GitHub) refuses the sandbox's credential.
_CREDENTIAL_FAILURE_MARKERS = (
    "invalid or expired git gateway credential",
    "authentication failed",
    "could not read username",
    "returned error: 401",
    "returned error: 403",
)


# The gateway's answer for a repository the session has not opened; the agent can do that itself.
_NOT_OPENED_MARKER = "is not open in this session"


def _is_credential_failure(output: str) -> bool:
    lowered = output.lower()
    return any(marker in lowered for marker in _CREDENTIAL_FAILURE_MARKERS)


@dataclass(frozen=True)
class _Plan:
    """What is published: the commits up to ``head`` that no remote branch has, parents first."""

    head: str
    commits: tuple[NewCommit, ...]
    # Where the remote branch is; empty: it does not exist yet.
    remote: str = ""
    # ``remote`` is not an ancestor and may be replaced (``--force-with-lease``).
    forced: bool = False
    # A branch with no commit of its own is not worth creating.
    nothing: bool = False

    @property
    def created(self) -> bool:
        return not self.remote

    @property
    def lease(self) -> str | None:
        return self.remote if self.forced else None

    @property
    def bases(self) -> list[str]:
        """The published commits the new ones are built on."""
        new = {commit.sha for commit in self.commits}
        return sorted({p for commit in self.commits for p in commit.parents if p not in new})


def repository_of(remote_url: str, host: str = "github.com", *, nested: bool = False) -> str:
    """``owner/name`` of an origin URL on ``host`` (https, ssh or scp form), else a refusal.
    ``nested`` accepts GitLab's ``group/subgroup/name``.

    The host is compared exactly: ``https://evil.example/github.com/acme/app`` is not GitHub.
    """
    text = remote_url.strip()
    scp = re.match(r"^git@([^:/]+):(.+)$", text)
    if scp:
        found_host, path = scp.group(1), scp.group(2)
    else:
        parsed = urlparse(text)
        if parsed.scheme not in ("https", "ssh") or parsed.username not in (None, "git"):
            raise PublishError(f"The 'origin' remote is not a GitHub repository on {host}.")
        found_host, path = parsed.hostname or "", parsed.path
    match = (_NESTED_PATH if nested else _PATH).match(path)
    if found_host.lower() != host.lower() or match is None:
        raise PublishError(f"The 'origin' remote is not a repository on {host}.")
    return f"{match.group(1)}/{match.group(2).removesuffix('.git')}"


def _validated_branch(branch: str) -> str:
    if not is_valid_branch(branch):
        raise PublishError(f"'{branch}' is not a branch name that can be published.")
    return branch


def _hash(text: str) -> str:
    """A commit's hash as the sandbox printed it. The agent controls the sandbox, and this goes on
    the command line of the platform's own git, where ``--upload-pack=...`` would run a program."""
    if not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", text):
        raise PublishError("git gave no usable commit in the sandbox.")
    return text


class _Sandbox:
    """The sandbox side of a publication: credential-free git in the repository folder."""

    def __init__(self, driver: SandboxDriverProtocol, session_id: str, folder: str) -> None:
        self.driver, self.session_id, self.folder = driver, session_id, folder

    async def run(self, command: str) -> ExecResult:
        return await self.driver.exec_command(
            self.session_id, command, workdir=self.folder, timeout_seconds=SANDBOX_TIMEOUT_SECONDS
        )

    async def git(self, command: str) -> str:
        result = await self.run(command)
        if result.exit_code != 0:
            detail = (result.stderr or result.stdout or "no output").strip()
            raise PublishError(f"`{command.split(' | ')[0]}` failed: {detail}")
        return result.stdout.strip()

    async def fetch_branch(self, branch: str, *, required: bool) -> bool:
        """Bring one remote branch into ``origin/<branch>``; whether it exists on the remote.

        An explicit refspec, because a shallow clone's fetch configuration tracks one branch. A
        branch that no longer exists on the remote (deleted after its pull request merged) leaves
        no stale tracking ref behind.
        """
        quoted = shlex.quote(branch)
        command = f"git fetch --quiet origin +refs/heads/{quoted}:refs/remotes/origin/{quoted}"
        result = await self.run(command)
        # The platform renews the sandbox's gateway capability well before its hour ends and the
        # gateway still serves a spent one during a turn, so a refusal is not a passing expiry.
        if result.exit_code != 0 and _NOT_OPENED_MARKER in result.stderr + result.stdout:
            raise PublishError(
                "This repository is not open in this session, so its remote could not be read. "
                "Open it with clone_repository (the existing clone and its commits are kept), "
                "then publish again."
            )
        if result.exit_code != 0 and _is_credential_failure(result.stderr + result.stdout):
            raise PublishError(
                "The sandbox's git credential for the platform was refused "
                f"({(result.stderr or result.stdout).strip()[:200]}). This is not a "
                "problem with the repository or the branch: report it to the person instead "
                "of working around it."
            )
        if result.exit_code == 0:
            return True
        if required:
            detail = (result.stderr or result.stdout or "no output").strip()
            raise PublishError(f"`git fetch` of {branch} failed: {detail}")
        if "couldn't find remote ref" in (result.stderr + result.stdout).lower():
            await self.run(f"git update-ref -d refs/remotes/origin/{quoted}")
        return False

    async def bundle(self, plan: _Plan) -> bytes:
        path = f"/tmp/majordome-publish-{uuid.uuid4().hex}.bundle"
        try:
            exclude = "".join(f" ^{base}" for base in plan.bases)
            await self.git(f"git bundle create --quiet {path} HEAD{exclude}")
            return await read_bytes(self.driver, self.session_id, path, max_bytes=MAX_BUNDLE_BYTES)
        except BlobTooLargeError as err:
            raise PublishError(
                f"The new commits are too large to publish ({err}). Split the work or remove "
                "large generated files from the commits."
            ) from err
        finally:
            await self.run(f"rm -f {path}")

    async def resync(self, branch: str) -> None:
        """Move the local branch onto the published commits, keeping uncommitted work."""
        quoted = shlex.quote(branch)
        await self.fetch_branch(branch, required=True)
        await self.git(
            f"git reset --quiet --mixed origin/{quoted}"
            f" && (git branch --set-upstream-to=origin/{quoted} >/dev/null 2>&1 || true)"
        )


@dataclass(frozen=True)
class OtherForge:
    """A forge besides GitHub the publisher pushes to, chosen by the origin's host. It has no
    App to re-create commits: they are pushed as they are (or signed with the member's key),
    with the turn's credential for it (``PublishSpec.forge_tokens``)."""

    kind: str
    web_url: str
    # The user name and password git sends a credential as.
    git_login: Callable[[str], tuple[str, str]]


@dataclass(frozen=True)
class _Target:
    kind: str
    host: str
    base_url: str
    git_login: Callable[[str], tuple[str, str]]

    @property
    def label(self) -> str:
        return FORGE_LABELS.get(self.kind, self.kind)


def _github_login(token: str) -> tuple[str, str]:
    return "x-access-token", token


class BranchPublisher:
    """Publishes the working branch of one sandbox session."""

    def __init__(
        self,
        driver: SandboxDriverProtocol,
        api_url: str,
        mint_app_token: AppTokenMinter,
        git_base_url: str | None = None,
        *,
        others: tuple[OtherForge, ...] = (),
    ) -> None:
        self._driver = driver
        self._api_url = api_url.rstrip("/")
        self._mint_app_token = mint_app_token
        web = github_web_url(api_url)
        # Where the platform pushes and fetches: GitHub's web host (tests point it elsewhere).
        self._github = _Target(
            "github",
            urlparse(web).hostname or "github.com",
            (git_base_url or web).rstrip("/"),
            _github_login,
        )
        self._others = others

    def _target(self, remote_url: str) -> _Target:
        """The forge ``remote_url`` is on: one of the others when its host is theirs."""
        scp = re.match(r"^git@([^:/]+):", remote_url.strip())
        host = (scp.group(1) if scp else urlparse(remote_url.strip()).hostname or "").lower()
        for other in self._others:
            if host and host == (urlparse(other.web_url).hostname or "").lower():
                return _Target(other.kind, host, other.web_url.rstrip("/"), other.git_login)
        return self._github

    async def publish(self, session_id: str, spec: PublishSpec) -> PublishResult:
        sandbox = _Sandbox(self._driver, session_id, await self._repository_dir(session_id, spec))
        branch = await self._branch_to_publish(sandbox, spec.branch)
        remote = await sandbox.git("git config --get remote.origin.url")
        target = self._target(remote)
        repository = repository_of(remote, target.host, nested=target.kind != "github")
        if spec.identities:
            # Whatever identity this clone commits with is the session's too (an older setting,
            # one the project asks for).
            configured = await sandbox.run("git config user.email")
            here = configured.stdout.strip().lower()
            spec = replace(spec, identities=(*spec.identities, here) if here else spec.identities)
        by_api = spec.signing_mode == SigningMode.GITHUB_APP and target.kind == "github"
        plan = await self._plan(sandbox, branch, spec, by_api=by_api)
        result = PublishResult(
            repository,
            branch,
            plan.remote,
            "github_api" if by_api else "git_push",
            default_branch=await self._default_branch(sandbox, spec.default_branch),
            forge=target.kind,
            moved=False,
        )
        if plan.nothing or plan.head == plan.remote:
            return result
        credential = await self._write_credential(repository, spec, target)
        result.notices += [credential.notice] if credential.notice else []
        try:
            async with (
                HostRepository(
                    f"{target.base_url}/{repository}.git", credential.password, credential.user
                ) as host,
                self._github_commits(repository, credential, target) as github,
            ):
                if plan.commits:
                    if plan.bases:
                        await host.fetch_commits(plan.bases)
                    if await host.import_bundle(await sandbox.bundle(plan)) != plan.head:
                        raise PublishError(f"{branch} changed while it was published; try again.")
                else:
                    await host.fetch_commits([plan.head])
                if not by_api and plan.remote not in ("", *plan.bases):
                    # Moved past commits it did not have (it follows main): git needs the way
                    # from one to the other to see that nothing is lost.
                    await host.fetch_history(plan.bases or [plan.head], since=plan.remote)
                publication = _Publication(host, github, plan, spec, result)
                if by_api:
                    await publication.through_api()
                else:
                    await publication.by_push()
        except HostGitError as err:
            raise PublishError(str(err)) from err
        result.moved, result.commits = True, len(plan.commits)
        if result.head_sha != plan.head:
            await sandbox.resync(branch)
        else:
            await sandbox.fetch_branch(branch, required=False)
        if plan.created:
            result.notices.append(f"Created the branch {branch} on {target.label}.")
        return result

    def _github_commits(
        self, repository: str, credential: _Credential, target: _Target
    ) -> GitHubCommits:
        # Another forge's credential never goes to GitHub: nothing asks for its commits there.
        token = credential.password if target.kind == "github" else ""
        return GitHubCommits(self._api_url, repository, token, as_app=credential.as_app)

    async def _repository_dir(self, session_id: str, spec: PublishSpec) -> str:
        try:
            return await resolve_repository_dir(self._driver, session_id, spec.path or None)
        except RepositoryNotFoundError as err:
            raise PublishError(str(err)) from err

    async def _branch_to_publish(self, sandbox: _Sandbox, wanted: str) -> str:
        # The plan, the bundle and the re-sync all work on HEAD: another name would receive it.
        if wanted:
            _validated_branch(wanted)
        current = await self._current_branch(sandbox)
        if wanted and wanted != current:
            raise PublishError(
                f"Only the checked-out branch ({current}) can be published: switch to {wanted} "
                "first, then publish again."
            )
        return _validated_branch(current)

    @staticmethod
    async def _current_branch(sandbox: _Sandbox) -> str:
        branch = await sandbox.git("git branch --show-current")
        if not branch:
            raise PublishError("No branch is checked out (detached HEAD); create or switch to one.")
        return branch

    async def _plan(
        self, sandbox: _Sandbox, branch: str, spec: PublishSpec, *, by_api: bool
    ) -> _Plan:
        """What the remote does not have yet, and how its branch moves."""
        exists = await sandbox.fetch_branch(branch, required=False)
        # A branch merged and deleted on the forge must not pass for one that holds its commits.
        await sandbox.run("git remote prune origin")
        head = _hash(await sandbox.git("git rev-parse HEAD"))
        if exists:
            remote = _hash(
                await sandbox.git(f"git rev-parse refs/remotes/origin/{shlex.quote(branch)}")
            )
            ancestor = await sandbox.run(f"git merge-base --is-ancestor {remote} HEAD")
            if ancestor.exit_code != 0 and not spec.force_with_lease:
                raise PublishError(
                    f"origin/{branch} has commits this branch does not: fetch and rebase "
                    f"(git rebase origin/{branch}), then publish again."
                )
            commits = await self._new_commits(sandbox)
            return _Plan(head, commits, remote, forced=ancestor.exit_code != 0)
        default = await self._default_branch(sandbox, spec.default_branch)
        has_default = await sandbox.fetch_branch(default, required=False)
        if by_api and not await sandbox.git("git for-each-ref --count=1 refs/remotes/origin/"):
            # An empty repository (just created on GitHub) takes a push, but no API call.
            raise PublishError(
                f"The repository has no {default} branch yet, and GitHub-signed commits "
                "can only be added to an existing branch. Create the repository with an "
                "initial commit (a README) on GitHub, then publish again."
            )
        commits = await self._new_commits(sandbox)
        if commits or not has_default:
            return _Plan(head, commits)
        contained = await sandbox.run(
            f"git merge-base --is-ancestor HEAD refs/remotes/origin/{shlex.quote(default)}"
        )
        return _Plan(head, commits, nothing=contained.exit_code == 0)

    async def _new_commits(
        self, sandbox: _Sandbox, *, unshallowed: bool = False
    ) -> tuple[NewCommit, ...]:
        """One command however many branches the remote has: thousands, in a large repository."""
        listed = await sandbox.git(
            "git -c log.showSignature=false log --reverse --topo-order --format='%H|%P|%ce' "
            "HEAD --not --remotes=origin --"
        )
        commits = []
        for line in listed.splitlines():
            sha, parents, email = line.split("|", 2)
            commits.append(NewCommit(_hash(sha), tuple(map(_hash, parents.split())), email.lower()))
        if any(not commit.parents for commit in commits) and not unshallowed:
            shallow = await sandbox.run("git rev-parse --is-shallow-repository")
            if shallow.stdout.strip() == "true":
                # The oldest commit of a shallow clone only looks like the first of the project:
                # published so, the branch would lose its history.
                await sandbox.git("git fetch --quiet --unshallow origin")
                return await self._new_commits(sandbox, unshallowed=True)
        return tuple(commits)

    @staticmethod
    async def _default_branch(sandbox: _Sandbox, configured: str) -> str:
        """The repository's own default branch (from the clone), else the organization's setting."""
        result = await sandbox.run("git symbolic-ref --short refs/remotes/origin/HEAD")
        name = result.stdout.strip().removeprefix("origin/")
        return name if result.exit_code == 0 and name else configured

    async def _write_credential(
        self, repository: str, spec: PublishSpec, target: _Target
    ) -> _Credential:
        """The credential to publish with, and a notice when it is not the usual one."""
        if target.kind == "github":
            return await github_write_credential(repository, spec, self._mint_app_token)
        token = spec.forge_tokens.get(target.kind)
        if not token:
            raise PublishError(
                f"No {target.label} credential can write to {repository}: add a {target.label} "
                "token under Settings > Git identity."
            )
        user, password = target.git_login(token)
        return _Credential(password, user)


@dataclass(frozen=True)
class _Credential:
    password: str
    user: str = "x-access-token"
    # The GitHub App's own token, not a person's.
    as_app: bool = False
    notice: str = ""


def installation_on(installations: Sequence[tuple[int, str]], repository: str) -> int | None:
    """The mapped installation on the account of ``owner/name``. GitHub's names ignore case."""
    owner = repository.split("/", 1)[0].lower()
    return next((i for i, login in installations if owner and login.lower() == owner), None)


async def github_write_credential(
    repository: str, spec: PublishSpec, mint_app_token: AppTokenMinter
) -> _Credential:
    """What changes ``repository`` on GitHub: the member's token when it is chosen, else the App's
    where the organization lets it act, else the member's."""
    if spec.token:
        return _Credential(spec.token)
    allowed = spec.app_may_act_on is None or spec.app_may_act_on(repository)
    if allowed:
        token = await mint_app_token(repository, installation_on(spec.installations, repository))
        if token:
            return _Credential(token, as_app=True)
    if spec.fallback_token:
        why = (
            f"no GitHub App installation can write to {repository} (map the App's installation to "
            "your organization under Settings > GitHub to have the App publish instead)"
            if allowed
            else f"your organization does not let its GitHub App act on {repository}"
        )
        return _Credential(
            spec.fallback_token, notice=f"Published with your GitHub account: {why}."
        )
    if not allowed:
        raise PublishError(
            f"Your organization does not let its GitHub App act on {repository} (Settings > "
            "GitHub, the App's repositories), and you have no linked GitHub account: link one "
            "under Settings > Git & version control."
        )
    raise PublishError(
        f"No GitHub credential can write to {repository}. The GitHub App gave no token (is its "
        "installation mapped to your organization under Settings > GitHub, with 'Contents: "
        "Read & write' on the repository?) and you have no linked GitHub account: link one "
        "under Settings > Git & version control."
    )


@dataclass
class _Publication:
    """The platform's side of one publication, once the commits are in its own repository."""

    host: HostRepository
    github: GitHubCommits
    plan: _Plan
    spec: PublishSpec
    result: PublishResult

    async def through_api(self) -> None:
        """Every new commit created again by GitHub; the branch moves when they all exist."""
        ours, others = await self._whose()
        for tip in self._tips(others):
            # GitHub's API would make them commits of the App: they go as they are.
            await self.host.publish_from(tip.sha)
            await self.host.push(self.github.temporary_branch())
        published: dict[str, str] = {}
        for commit in ours:
            parents = [published.get(parent, parent) for parent in commit.parents]
            message = await self._credited_message(commit.sha)
            published[commit.sha] = await self.github.create(self.host, commit, parents, message)
            self.result.rewritten.append((commit.sha, published[commit.sha]))
        self._finish(published)
        await self.github.move(
            self.result.branch,
            self.result.head_sha,
            created=self.plan.created,
            lease=self.plan.lease,
        )
        self.result.unsigned = self.github.unsigned
        if self.github.unsigned:
            self.result.notices.append(
                f"GitHub did not sign {self.github.unsigned} of these commits: it signs merges, "
                "links, submodules and executable files for a GitHub App only, not for a "
                "person's account."
            )

    async def by_push(self) -> None:
        key = self.spec.signing_key
        published: dict[str, str] = {}
        if self.spec.signing_mode == SigningMode.GPG_KEY and key is not None:
            ours, _ = await self._whose()
            if ours:
                published = await self.host.resign([commit.sha for commit in ours], key)
                self.result.rewritten.extend(published.items())
                self.result.notices.append("Signed with your GPG key on publication.")
        self._finish(published)
        await self.host.publish_from(self.result.head_sha)
        await self.host.push(self.result.branch, lease=self.plan.lease)

    def _finish(self, published: dict[str, str]) -> None:
        self.result.head_sha = published.get(self.plan.head, self.plan.head)

    async def _whose(self) -> tuple[list[NewCommit], list[NewCommit]]:
        """The session's own commits with those built on them (made here, then), and the ones
        someone else made that GitHub does not have: those are neither signed nor re-created."""
        known = await self._known_to_github() if self.result.forge == "github" else set()
        ours: dict[str, NewCommit] = {}
        others: list[NewCommit] = []
        for commit in self.plan.commits:
            if any(parent in ours for parent in commit.parents) or not (
                commit.sha in known or self._is_someone_elses(commit)
            ):
                ours[commit.sha] = commit
            elif commit.sha not in known:
                others.append(commit)
        if others:
            people = ", ".join(sorted({c.committer_email for c in others})[:MAX_NAMED_PEOPLE])
            self.result.notices.append(
                f"{len(others)} commit(s) made by someone else ({people[:200]}) were published as "
                "they are, without a new signature."
            )
        return list(ours.values()), others

    @staticmethod
    def _tips(commits: list[NewCommit]) -> list[NewCommit]:
        built_on = {parent for commit in commits for parent in commit.parents}
        return [commit for commit in commits if commit.sha not in built_on]

    def _is_someone_elses(self, commit: NewCommit) -> bool:
        return bool(self.spec.identities) and commit.committer_email not in self.spec.identities

    async def _known_to_github(self) -> set[str]:
        """New commits GitHub has although no branch the sandbox tracks does: another branch
        fetched by name, a pull request's head. Asked, newest first, only for the ones that were
        merged in or carry another committer; a commit GitHub has comes with its ancestors."""
        by_sha = {commit.sha: commit for commit in self.plan.commits}
        own_line, tip = set(), by_sha.get(self.plan.head)
        while tip is not None:
            own_line.add(tip.sha)
            tip = by_sha.get(tip.parents[0]) if tip.parents else None
        known: set[str] = set()
        for commit in reversed(self.plan.commits):
            if commit.sha not in known:
                merged = commit.sha not in own_line
                if not (merged or self._is_someone_elses(commit)):
                    continue
                if not await self.github.has(commit.sha):
                    continue
                known.add(commit.sha)
            known.update(parent for parent in commit.parents if parent in by_sha)
        return known

    async def _credited_message(self, sha: str) -> str:
        """The commit's message, crediting the member, and its author when that is someone else:
        GitHub makes the App the author of what it signs."""
        credited = list(self.spec.co_authors)
        author = await self.host.author_of(sha)
        # The host is github.com's or the Enterprise Server's.
        is_app = "[bot]@users.noreply." in author.email
        if self.spec.identities and author.email.lower() not in self.spec.identities and not is_app:
            credited.append(author)
        message = await self.host.text("log", "-1", "--format=%B", sha)
        return format_commit_message(message, credited)
