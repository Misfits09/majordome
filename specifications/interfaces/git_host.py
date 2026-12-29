"""A git forge the platform works with: GitHub, GitLab (including self-hosted), Bitbucket Cloud.

``git-engine`` implements one ``GitHostProtocol`` per forge. The platform picks the forge of a
repository from its remote URL (``owns``), so publishing, opening a change request (a GitHub pull
request, a GitLab merge request), reading CI state and reading webhooks go through one contract;
the sandbox still never holds a credential (it clones through the platform's git gateway and
publishes through the platform).

Forges besides GitHub also implement ``ForgeApiProtocol``: what the agent's ``forge_*`` tools and
the missions' deliveries do on a change request, its CI and its issues, in terms no forge owns.
GitHub keeps its own, richer tools.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import Protocol
from urllib.parse import urlparse

from specifications.interfaces.automation import HOST_KINDS, TriggerEvent
from specifications.interfaces.git import PushEvent, RepoEvent

GITHUB_COM = "https://github.com"
GITHUB_COM_API = "https://api.github.com"


def github_api_url() -> str:
    """The GitHub API this deployment uses (``GITHUB_API_URL``; github.com without it)."""
    return (os.getenv("GITHUB_API_URL") or GITHUB_COM_API).rstrip("/")


def github_web_url(api_url: str | None = None) -> str:
    """The web address of that GitHub: ``https://github.com``, or a GitHub Enterprise Server's."""
    parsed = urlparse(api_url or github_api_url())
    host = parsed.hostname or "github.com"
    if host == "api.github.com":
        return GITHUB_COM
    port = f":{parsed.port}" if parsed.port else ""
    return f"{parsed.scheme or 'https'}://{host}{port}"


# The forges reached through ``ForgeApiProtocol`` (every one but GitHub).
FORGE_KINDS: tuple[str, ...] = tuple(kind for kind in HOST_KINDS if kind != "github")
FORGE_LABELS: dict[str, str] = {
    "github": "GitHub",
    "gitlab": "GitLab",
    "bitbucket": "Bitbucket",
}


class ForgeError(RuntimeError):
    """A forge refused a request, or cannot do it; the message says why, to the agent."""


@dataclass(frozen=True)
class ForgeAccess:
    """The credential a call on a forge uses: held by the platform, never given to the model."""

    token: str = field(repr=False)
    # Who the forge sees acting ("@ada", "the deployment's GitLab token").
    actor: str = ""


@dataclass(frozen=True)
class ChangeDetails:
    number: int
    title: str
    state: str
    source_branch: str
    target_branch: str
    author: str = ""
    description: str = ""
    url: str = ""
    head_sha: str = ""
    draft: bool = False


@dataclass(frozen=True)
class FileChange:
    path: str
    # "added", "deleted", "renamed" or "modified".
    status: str
    patch: str = ""


@dataclass(frozen=True)
class ThreadNote:
    author: str
    body: str


@dataclass(frozen=True)
class ReviewThread:
    """A discussion on a change request; ``path`` is empty for a general one."""

    id: str
    notes: tuple[ThreadNote, ...]
    path: str = ""
    line: int | None = None
    resolved: bool = False


@dataclass(frozen=True)
class CiJob:
    # What ``job_log`` and ``retry_job`` take.
    id: str
    name: str
    # ``success``, ``failure``, ``pending`` or ``none``.
    state: str
    url: str = ""


@dataclass(frozen=True)
class InlineNote:
    path: str
    line: int
    body: str


@dataclass(frozen=True)
class ForgeIssue:
    number: int
    title: str
    state: str
    author: str = ""
    labels: tuple[str, ...] = ()
    body: str = ""
    url: str = ""
    notes: tuple[ThreadNote, ...] = ()


@dataclass(frozen=True)
class ChangeRequest:
    """A pull request (GitHub) or merge request (GitLab) the platform opened."""

    repository: str
    number: int
    url: str


class GitHostProtocol(Protocol):
    kind: str
    # The forge's web address (``https://github.com``, ``https://gitlab.example.com``).
    web_url: str

    def git_login(self, token: str) -> tuple[str, str]:
        """The user name and password git sends ``token`` as over HTTP Basic authentication."""
        ...

    def owns(self, remote_url: str) -> bool:
        """Whether a repository's ``origin`` URL is on this forge."""
        ...

    def repository_of(self, remote_url: str) -> str:
        """``owner/name`` (GitLab: ``group/subgroup/name``) of a remote on this forge."""
        ...

    def verify_webhook(self, raw_body: bytes, headers: dict[str, str]) -> None:
        """Raise ``ValueError`` unless the webhook is authentic (fails closed without a secret)."""
        ...

    def with_webhook_secret(self, secret: str) -> GitHostProtocol:
        """This forge, verifying webhooks with ``secret`` (an organization's own)."""
        ...

    def trigger_event(self, raw_body: bytes, headers: dict[str, str]) -> TriggerEvent | None: ...

    def repo_event(self, raw_body: bytes, headers: dict[str, str]) -> RepoEvent | None: ...

    def pushed_branches(self, raw_body: bytes, headers: dict[str, str]) -> tuple[PushEvent, ...]:
        """The branches a push webhook moved (the webhook already verified); () for another."""
        ...

    async def open_change_request(
        self, repository: str, *, head: str, base: str, title: str, body: str, token: str
    ) -> ChangeRequest: ...


class ForgeApiProtocol(GitHostProtocol, Protocol):
    """A forge's change requests, CI and issues. Every method raises ``ForgeError``."""

    @property
    def deployment_token(self) -> str:
        """The deployment's own token, for an organization allowed to use it; "" without one."""
        ...

    async def may_develop(self, repository: str, author_id: str, token: str) -> bool:
        """Whether the forge says ``author_id`` may write to ``repository``; False when it does
        not say, never an error."""
        ...

    async def whoami(self, token: str) -> str:
        """The user name ``token`` belongs to; raises when the forge refuses it."""
        ...

    async def read_file(self, repository: str, path: str, ref: str, token: str) -> str: ...

    async def list_changes(
        self, repository: str, state: str, page: int, token: str
    ) -> list[ChangeDetails]:
        """``state``: "open", "merged" or "closed"."""
        ...

    async def change(self, repository: str, number: int, token: str) -> ChangeDetails: ...

    async def find_change(self, repository: str, branch: str, token: str) -> ChangeDetails | None:
        """The open (else latest) change request of ``branch``."""
        ...

    async def change_files(self, repository: str, number: int, token: str) -> list[FileChange]: ...

    async def conflicted(self, repository: str, number: int, token: str) -> bool | None:
        """Whether the change request conflicts with its base; ``None`` while the forge is
        still working it out."""
        ...

    async def threads(self, repository: str, number: int, token: str) -> list[ReviewThread]: ...

    async def jobs(self, repository: str, sha: str, token: str) -> list[CiJob]:
        """The jobs of the latest CI run on ``sha`` (none when no CI ran)."""
        ...

    async def job_log(self, repository: str, job_id: str, token: str) -> str: ...

    async def retry_job(self, repository: str, job_id: str, token: str) -> None: ...

    async def comment(self, repository: str, number: int, body: str, token: str) -> str:
        """Comment on a change request; the comment's URL."""
        ...

    async def review(
        self,
        repository: str,
        number: int,
        *,
        event: str,
        body: str,
        notes: list[InlineNote],
        token: str,
    ) -> list[InlineNote]:
        """Post one review: ``event`` is "comment", "approve" or "request_changes". Returns the
        notes the forge would not place on their line."""
        ...

    async def reply(
        self, repository: str, number: int, thread_id: str, body: str, token: str
    ) -> None: ...

    async def resolve(self, repository: str, number: int, thread_id: str, token: str) -> None: ...

    async def edit_change(
        self, repository: str, number: int, fields: dict[str, str], token: str
    ) -> None:
        """Change ``title``, ``body`` or ``base``."""
        ...

    async def merge(self, repository: str, number: int, squash: bool, token: str) -> None: ...

    async def close(self, repository: str, number: int, token: str) -> None: ...

    async def list_issues(
        self, repository: str, state: str, query: str, token: str
    ) -> list[ForgeIssue]: ...

    async def issue(self, repository: str, number: int, token: str) -> ForgeIssue: ...

    async def create_issue(
        self, repository: str, title: str, body: str, labels: list[str], token: str
    ) -> ForgeIssue: ...

    async def comment_issue(self, repository: str, number: int, body: str, token: str) -> None: ...

    async def set_issue_state(
        self, repository: str, number: int, open_: bool, token: str
    ) -> None: ...
