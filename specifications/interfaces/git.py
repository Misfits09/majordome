"""
Interface definitions for Git Operations & GitHub Webhook Ingress.
"""

from abc import ABC, abstractmethod
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from enum import Enum
from typing import Any

MAX_BRANCH_BYTES = 244  # refs/heads/<name> stays within the 255 bytes forges store.
# What ``git check-ref-format`` refuses anywhere in a name, besides control characters and spaces.
_REF_FORBIDDEN = ("..", "//", "@{", "~", "^", ":", "?", "*", "[", "\\")
# Git accepts these, but a branch is named by whoever opens a pull request, and the name ends up in
# commands an agent types.
_SHELL_OPERATORS = frozenset(";|&$`<>\"'")


def is_valid_branch(name: str) -> bool:
    """Whether ``name`` is a branch git accepts (``git check-ref-format --branch``), without
    invisible characters or shell operators. It may still hold ``#``, ``+``, ``(`` or ``%``:
    quote it for a shell and encode it in an address.
    """
    if not name or len(name.encode(errors="replace")) > MAX_BRANCH_BYTES:
        return False
    if name in ("@", "HEAD") or name.startswith("-") or name.endswith("."):
        return False
    if any(ch.isspace() or not ch.isprintable() or ch in _SHELL_OPERATORS for ch in name):
        return False
    if any(sequence in name for sequence in _REF_FORBIDDEN):
        return False
    return all(
        part and not part.startswith(".") and not part.endswith(".lock") for part in name.split("/")
    )


class SigningMode(str, Enum):
    GITHUB_APP = "github_app"
    GPG_KEY = "gpg_key"
    SSH_KEY = "ssh_key"
    NONE = "none"


class NothingToCommitError(RuntimeError):
    """The repository holds no change to commit."""


@dataclass
class CoAuthor:
    name: str
    email: str


@dataclass(frozen=True)
class SigningKey:
    """A member's GPG key the platform signs their published commits with.

    It is used on the platform only, in a throwaway keyring, when ``git_push`` publishes: it is
    never given to a sandbox.
    """

    fingerprint: str
    private_key: str = field(repr=False)
    passphrase: str = field(default="", repr=False)


@dataclass
class CommitSpec:
    message: str
    # Branch to commit on: checked out when it exists, else created here; empty means "the branch that is currently checked out".
    branch: str = ""
    co_authors: list[CoAuthor] = field(default_factory=list)
    signing_mode: SigningMode = SigningMode.GITHUB_APP
    gpg_key_id: str | None = None
    # Identity recorded as author/committer; None falls back to the engine's bot identity.
    committer_name: str | None = None
    committer_email: str | None = None
    # Author identity when distinct from committer; None falls back to committer.
    author_name: str | None = None
    author_email: str | None = None
    # The repository folder, absolute or relative to /workspace. Empty: the session's active
    # repository, /workspace itself, or the one repository found under it.
    path: str = ""
    # Rewrite the branch's last commit (its message becomes ``message``) instead of adding one,
    # for a pull request kept to a few commits. Publishing it then needs ``force_with_lease``.
    amend: bool = False


@dataclass
class PublishSpec:
    """How a branch leaves the sandbox: the one path that holds write credentials.

    The sandbox hands over a bundle of the branch's new commits; everything else happens on the
    platform. ``GITHUB_APP`` creates them again through GitHub's API so GitHub signs them (verified
    as the App, or as the member when ``token`` is the member's own); ``GPG_KEY`` with a
    ``signing_key`` re-creates them signed with it; any other mode pushes them as they are.
    Commits a remote branch has are never re-created, nor are other people's (``identities``).
    """

    # Empty means "the branch that is currently checked out".
    branch: str = ""
    signing_mode: SigningMode = SigningMode.NONE
    # The member's own write token; the GitHub App's is minted when this is None.
    token: str | None = None
    # Used only when no GitHub App token can be minted (no installation is mapped to the
    # organization): the member's own token, so their access to the repository is enough.
    fallback_token: str | None = None
    # The repository folder, absolute or relative to /workspace. Empty: /workspace itself, or
    # the one repository found under it.
    path: str = ""
    installations: tuple[tuple[int, str], ...] = ()
    # Whether the organization lets the GitHub App act on ``owner/name``; ``None``: on any.
    app_may_act_on: Callable[[str], bool] | None = field(default=None, repr=False, compare=False)
    # E-mail addresses the session's own commits carry (the bot's, the member's); empty: every new
    # commit is taken for the session's.
    identities: tuple[str, ...] = ()
    default_branch: str = "main"
    force_with_lease: bool = False
    signing_key: SigningKey | None = field(default=None, repr=False)
    # Credited on every commit GitHub re-creates (``GITHUB_APP``), whatever made it: the
    # ``git_commit`` tool or a plain ``git commit`` in the shell.
    co_authors: tuple[CoAuthor, ...] = ()
    # Forge kind -> the credential to publish with on it, for the forges besides GitHub (the
    # member's own, else the deployment's when their organization may use it). They have no App:
    # there is no signed replay there.
    forge_tokens: Mapping[str, str] = field(default_factory=dict, repr=False)


@dataclass
class PublishResult:
    repository: str
    branch: str
    head_sha: str
    via: str  # "github_api" | "git_push"
    commits: int = 0
    # ``False``: there was nothing to publish. ``head_sha`` is then what the remote branch is at,
    # empty when there is none.
    moved: bool = True
    # Commits ``via`` "github_api" that GitHub did not sign.
    unsigned: int = 0
    # Things the member should know about what was published.
    notices: list[str] = field(default_factory=list)
    # (local, published) hashes of commits re-created on publication (signed by GitHub or with
    # the member's key, or credited to them); the sandbox's branch then points at the published
    # ones. Empty when the commits were pushed as they are.
    rewritten: list[tuple[str, str]] = field(default_factory=list)
    # The repository's own default branch (from its clone), else the setting's: where a pull
    # request goes unless the caller names another base.
    default_branch: str = ""
    # The forge it was published to (``HOST_KINDS``): where its change request opens.
    forge: str = "github"


@dataclass(frozen=True)
class PullRequestSpec:
    """The pull request to open for a published branch."""

    title: str
    body: str = ""
    # The branch to merge into; empty: the repository's own default branch.
    base: str = ""
    # ``owner/name`` to open it in when the branch was published to a fork; empty: where the
    # branch is.
    repository: str = ""
    # The member's own token, to open it as them; the credential that publishes otherwise.
    token: str | None = field(default=None, repr=False)


@dataclass(frozen=True)
class OpenedPullRequest:
    url: str
    # ``False``: the branch had one open already, which was left as it was.
    created: bool = True
    notices: tuple[str, ...] = ()


@dataclass
class WebhookTrigger:
    provider: str  # "github"
    event_type: str  # "issues.labeled", "issue_comment.created", "pull_request"
    repo_full_name: str
    issue_or_pr_number: int
    sender_login: str
    branch_name: str | None = None
    prompt_text: str = ""
    # The GitHub App installation the event came through; maps the event to an organization.
    installation_id: int | None = None


@dataclass(frozen=True)
class RepoEvent:
    """Something that happened on a repository that a session following it may care about."""

    # "pull_request.closed", "pull_request.reopened" (Bitbucket has none), "check_suite.completed",
    # "review.submitted", "comment.created"
    kind: str
    repo_full_name: str
    summary: str
    pr_numbers: tuple[int, ...] = ()
    branch: str | None = None
    actor: str = ""
    url: str = ""
    # CI outcome ("success", "failure", ...) or review state, when the event has one.
    outcome: str = ""
    # The pull request will not change any more (merged or closed).
    ends_watch: bool = False
    # The author is a repository insider; only their events may start a turn on their own.
    trusted: bool = False
    installation_id: int | None = None
    # As ``TriggerEvent.unverified_author``.
    unverified_author: str = ""
    # The commit a CI event is about: a run for an older commit must not wake a session that
    # has pushed since.
    head_sha: str = ""
    # The head a pull request had before new commits, where the forge says it.
    before_sha: str = ""
    # A comment or review that speaks to the agent ("@majordome", "/fix", ...).
    mentions_agent: bool = False
    # What a comment or review says, whole: how the agent's own is told from a person's.
    text: str = ""
    # The forge it happened on: which tools the agent answers with.
    forge: str = "github"

    @property
    def is_ci(self) -> bool:
        return is_ci_kind(self.kind)


# The event families that report a CI result: check suites and runs, workflow runs (GitHub),
# pipelines and build statuses (delivered as check suites), and commit statuses.
_CI_EVENT_FAMILIES = frozenset({"check_suite", "check_run", "workflow_run", "status"})


def is_ci_kind(kind: str) -> bool:
    return kind.partition(".")[0] in _CI_EVENT_FAMILIES


@dataclass(frozen=True)
class PushEvent:
    """A branch of a repository moved: the external sources that follow it read it again.

    Kept apart from ``RepoEvent`` on purpose: a push is news for a source, not for the sessions
    that follow a pull request (they hear about their own pushes from their turn)."""

    repo_full_name: str
    branch: str
    head_sha: str
    installation_id: int | None = None


class GitEngineProtocol(ABC):
    """Contract for Git operations and automated GitHub session management."""

    @abstractmethod
    async def create_commit(
        self,
        session_id: str,
        spec: CommitSpec,
    ) -> str:
        """
        Formats commit message with Co-authored-by trailers, executes signing,
        and creates commit. Returns commit SHA. Raises ``NothingToCommitError`` when nothing
        changed, rather than returning the previous commit's.
        """
        pass

    @abstractmethod
    async def publish_branch(self, session_id: str, spec: PublishSpec) -> PublishResult:
        """Pushes the working branch to GitHub, signed by GitHub when ``spec`` asks for it.

        Raises with the reason when the branch cannot be published; never reports a
        publication that did not happen.
        """
        pass

    @abstractmethod
    async def open_pull_request(
        self, published: PublishResult, publish: PublishSpec, request: PullRequestSpec
    ) -> OpenedPullRequest:
        """Opens a pull request for the branch ``publish_branch`` published with ``publish``, or
        returns the one it already has.

        Raises when no credential is available or the forge refuses: a pull request link is
        never fabricated.
        """
        pass

    @abstractmethod
    async def handle_webhook(
        self,
        raw_body: bytes,
        headers: dict[str, Any],
    ) -> WebhookTrigger | None:
        """
        Verifies HMAC signature, extracts event, and returns trigger object
        if action should start or resume an agent session.
        """
        pass

    @abstractmethod
    def parse_repo_event(self, raw_body: bytes, headers: dict[str, Any]) -> RepoEvent | None:
        """The repository event a verified webhook reports, for sessions following that repository."""
        pass
