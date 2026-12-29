"""Commits GitHub signs: a branch's new commits created again through GitHub's API.

GitHub signs a commit made through its Git Data API when a GitHub App makes it and names no
author, so the App is its author and the people are credited in the message. That API takes any
file mode and any number of parents, and creates objects no branch points at: the branch moves
once, when every commit exists, so a failure at any commit leaves it as it was.

GitHub does not sign what a *person's* token creates there. With one, a commit goes through the
``createCommitOnBranch`` mutation, which GitHub signs for anyone, on a temporary branch. The
mutation knows neither file modes nor merges: such a commit is created unsigned, and counted.
"""

from __future__ import annotations

import asyncio
import base64
import logging
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import PurePosixPath
from types import TracebackType
from typing import Any
from urllib.parse import quote

import httpx

from git_engine.host_repo import FileChange, HostRepository
from git_engine.redirects import follow_renames

logger = logging.getLogger(__name__)

API_TIMEOUT_SECONDS = 60.0
SYMLINK_MODE, SUBMODULE_MODE, REGULAR_MODE = "120000", "160000", "100644"
MAX_FILE_BYTES = 20 * 1024 * 1024
# Text travels inside the request that creates its tree, up to this much per commit; the rest is
# uploaded file by file.
MAX_INLINE_BYTES = 4 * 1024 * 1024
# GitHub asks a client that creates much in a short time to wait (its secondary rate limit).
MAX_WAIT_SECONDS = 90.0
MAX_WAITS = 5


class PublishError(RuntimeError):
    """The branch could not be published; the message says why and what to do."""


@dataclass(frozen=True)
class NewCommit:
    """A commit of the branch that no remote branch has."""

    sha: str
    parents: tuple[str, ...]
    committer_email: str = ""


def graphql_url(api_url: str) -> str:
    """GitHub.com serves GraphQL beside the REST API; Enterprise Server under ``/api/graphql``."""
    base = api_url.rstrip("/")
    return base[: -len("/v3")] + "/graphql" if base.endswith("/api/v3") else f"{base}/graphql"


class GitHubCommits:
    """``async with GitHubCommits(...)``: one repository on GitHub, written with one credential."""

    def __init__(self, api_url: str, repository: str, token: str, *, as_app: bool) -> None:
        self._api_url = api_url.rstrip("/")
        self._repository = repository
        self._as_app = as_app
        self._client = httpx.AsyncClient(
            timeout=API_TIMEOUT_SECONDS,
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
                "User-Agent": "Majordome",
            },
            **follow_renames(),
        )
        # Blobs created here, which later commits name instead of sending them again.
        self._uploaded: set[str] = set()
        self._staging = ""
        self._temporary: list[str] = []
        # Commits GitHub created without signing them.
        self.unsigned = 0

    async def __aenter__(self) -> GitHubCommits:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        try:
            for branch in self._temporary:
                await self._remove(branch)
        finally:
            await self._client.aclose()

    async def _remove(self, branch: str) -> None:
        try:
            await self._call("DELETE", f"/git/refs/heads/{branch}")
        except PublishError as err:
            logger.warning("%s was left on %s: %s", branch, self._repository, err)

    def temporary_branch(self) -> str:
        """A name for a branch that holds commits until the real one does; removed at the end."""
        self._temporary.append(f"majordome-staging/{uuid.uuid4().hex}")
        return self._temporary[-1]

    # -- reading ---------------------------------------------------------------------------

    async def has(self, sha: str) -> bool:
        """Whether GitHub already holds this very commit (then so are all its ancestors)."""
        response = await self._send("GET", f"/git/commits/{sha}")
        if response.status_code in (404, 409, 422):
            return False
        _checked(response)
        return True

    async def head_of(self, branch: str) -> str:
        found = await self._call("GET", f"/git/ref/heads/{quote(branch, safe='/')}")
        return str((found.get("object") or {}).get("sha") or "")

    # -- commits ---------------------------------------------------------------------------

    async def create(
        self, host: HostRepository, commit: NewCommit, parents: Sequence[str], message: str
    ) -> str:
        """``commit`` created again on ``parents`` (the published hashes of its own)."""
        if not self._as_app and len(parents) == 1:
            changes = await host.changes(commit.parents[0], commit.sha)
            if _mutation_can_make(changes):
                return await self._through_mutation(host, commit, parents[0], changes, message)
        created = await self._call(
            "POST",
            "/git/commits",
            {
                "message": message or "(no message)",
                "tree": await self._tree(host, commit),
                "parents": list(parents),
            },
        )
        if not (created.get("verification") or {}).get("verified"):
            self.unsigned += 1
        return str(created["sha"])

    async def _tree(self, host: HostRepository, commit: NewCommit) -> str:
        """The commit's own tree, made on GitHub from the closest parent's."""
        wanted = await host.tree_of(commit.sha)
        trees = [await host.tree_of(parent) for parent in commit.parents]
        if wanted in trees:
            return wanted
        by_parent = [await host.changes(parent, commit.sha) for parent in commit.parents]
        if not by_parent:
            return await self._whole_tree(host, commit.sha, wanted, None)
        # What a merge took unchanged from any of its parents is on GitHub already.
        new = set.intersection(*({(c.path, c.blob) for c in changes} for changes in by_parent))
        closest = min(range(len(by_parent)), key=lambda index: len(by_parent[index]))
        changes = by_parent[closest]
        if not _replaces_folder_or_file(changes):
            entries = await self._entries(host, changes, new, inline=True)
            if await self._make_tree(entries, trees[closest]) == wanted:
                self._uploaded.update(c.blob for c in changes if (c.path, c.blob) in new)
                return wanted
        return await self._whole_tree(host, commit.sha, wanted, new)

    async def _whole_tree(
        self, host: HostRepository, sha: str, wanted: str, new: set[tuple[str, str]] | None
    ) -> str:
        """The tree listed file by file, for what cannot be told as changes to another."""
        files = await host.files(sha)
        fresh = {(f.path, f.blob) for f in files} if new is None else new
        if await self._make_tree(await self._entries(host, files, fresh, inline=False)) != wanted:
            raise PublishError(f"GitHub did not make the files of commit {sha[:8]} as they are.")
        return wanted

    async def _make_tree(self, entries: list[dict[str, str | None]], base: str = "") -> str:
        body: dict[str, object] = {"tree": entries}
        if base:
            body["base_tree"] = base
        return str((await self._call("POST", "/git/trees", body))["sha"])

    async def _entries(
        self,
        host: HostRepository,
        changes: Sequence[FileChange],
        new: set[tuple[str, str]],
        *,
        inline: bool,
    ) -> list[dict[str, str | None]]:
        entries: list[dict[str, str | None]] = []
        room = MAX_INLINE_BYTES if inline else 0
        for change in changes:
            if "\ufffd" in change.path:
                raise PublishError(
                    f"{change.path}: GitHub's API only takes file names in UTF-8. Rename the file."
                )
            entry: dict[str, str | None] = {
                "path": change.path,
                "mode": change.mode,
                "type": "commit" if change.mode == SUBMODULE_MODE else "blob",
                "sha": change.blob,
            }
            if change.status == "D":
                entry.update(mode=REGULAR_MODE, type="blob", sha=None)
            elif (
                change.mode != SUBMODULE_MODE
                and (change.path, change.blob) in new
                and change.blob not in self._uploaded
            ):
                data = await _content(host, change)
                text = _as_text(data) if len(data) <= room else None
                if text is None:
                    await self._upload(change.blob, data)
                else:
                    room -= len(data)
                    del entry["sha"]
                    entry["content"] = text
            entries.append(entry)
        return entries

    async def _upload(self, blob: str, data: bytes) -> None:
        body = {"content": base64.b64encode(data).decode("ascii"), "encoding": "base64"}
        await self._call("POST", "/git/blobs", dict(body))
        self._uploaded.add(blob)

    async def _through_mutation(
        self,
        host: HostRepository,
        commit: NewCommit,
        parent: str,
        changes: Sequence[FileChange],
        message: str,
    ) -> str:
        additions, size = [], 0
        for change in changes:
            if change.status != "D":
                data = await _content(host, change)
                size += len(data)
                additions.append(
                    {"path": change.path, "contents": base64.b64encode(data).decode("ascii")}
                )
        if size > MAX_FILE_BYTES:
            raise PublishError(
                f"Commit {commit.sha[:8]} is too large to publish through GitHub's API with your "
                f"account (over {MAX_FILE_BYTES // (1024 * 1024)} MB of file contents). Split it "
                "into smaller commits."
            )
        await self._stage(parent)
        headline, _, body = message.partition("\n")
        return await self._mutate(
            {
                "branch": {
                    "repositoryNameWithOwner": self._repository,
                    "branchName": self._staging,
                },
                "message": {"headline": headline.strip(), "body": body.strip()},
                "fileChanges": {
                    "additions": additions,
                    "deletions": [{"path": c.path} for c in changes if c.status == "D"],
                },
                "expectedHeadOid": parent,
            }
        )

    async def _stage(self, sha: str) -> None:
        """Point the temporary branch at ``sha``: the mutation only adds to a branch's head."""
        if self._staging:
            await self._call(
                "PATCH", f"/git/refs/heads/{self._staging}", {"sha": sha, "force": True}
            )
            return
        staging = self.temporary_branch()
        await self._call("POST", "/git/refs", {"ref": f"refs/heads/{staging}", "sha": sha})
        self._staging = staging

    async def _mutate(self, commit_input: dict[str, object]) -> str:
        query = (
            "mutation($input: CreateCommitOnBranchInput!) {"
            " createCommitOnBranch(input: $input) { commit { oid } } }"
        )
        response = await self._send(
            "POST",
            graphql_url(self._api_url),
            {"query": query, "variables": {"input": commit_input}},
        )
        payload = _checked(response)
        if payload.get("errors"):
            detail = "; ".join(str(e.get("message", "")) for e in payload["errors"])
            raise PublishError(f"GitHub refused the commit: {detail[:300]}")
        made = ((payload.get("data") or {}).get("createCommitOnBranch") or {}).get("commit") or {}
        if not made.get("oid"):
            raise PublishError("GitHub did not return the new commit.")
        return str(made["oid"])

    # -- the branch ------------------------------------------------------------------------

    async def move(self, branch: str, head: str, *, created: bool, lease: str | None) -> None:
        """Point ``branch`` at ``head``: created, moved forward, or (``lease``) replaced when it
        still is at that commit."""
        try:
            await self._move(branch, head, created=created, lease=lease)
        except _UnreachableError:
            # The answer was lost, not necessarily the request: asking again would find a branch
            # that "has commits this one does not", the ones just published.
            if await self.head_of(branch) != head:
                raise

    async def _move(self, branch: str, head: str, *, created: bool, lease: str | None) -> None:
        moved = f"{branch} moved on GitHub in the meantime: fetch and rebase, then publish again."
        if created:
            response = await self._send(
                "POST", "/git/refs", {"ref": f"refs/heads/{branch}", "sha": head}
            )
            if response.status_code == 422 and "already exists" in response.text:
                raise PublishError(moved)
        else:
            if lease is not None and await self.head_of(branch) != lease:
                raise PublishError(moved)
            response = await self._send(
                "PATCH",
                f"/git/refs/heads/{quote(branch, safe='/')}",
                {"sha": head, "force": lease is not None},
            )
            if response.status_code == 422 and "fast forward" in response.text:
                raise PublishError(moved)
        _checked(response)

    # -- HTTP ------------------------------------------------------------------------------

    async def _call(
        self, method: str, path: str, body: dict[str, object] | None = None
    ) -> dict[str, Any]:
        return _checked(await self._send(method, path, body))

    async def _send(
        self, method: str, path: str, body: dict[str, object] | None = None
    ) -> httpx.Response:
        url = path if "://" in path else f"{self._api_url}/repos/{self._repository}{path}"
        for _ in range(MAX_WAITS):
            response = await self._request(method, url, body)
            wait = _asked_to_wait(response)
            if wait is None:
                return response
            logger.info("GitHub asked to wait %ss while publishing %s", wait, self._repository)
            await asyncio.sleep(wait)
        return await self._request(method, url, body)

    async def _request(
        self, method: str, url: str, body: dict[str, object] | None
    ) -> httpx.Response:
        try:
            return await self._client.request(method, url, json=body)
        except httpx.HTTPError as err:
            raise _UnreachableError(f"GitHub could not be reached ({type(err).__name__}).") from err


class _UnreachableError(PublishError):
    """No answer came back; the request may have been carried out."""


async def _content(host: HostRepository, change: FileChange) -> bytes:
    data = await host.blob(change.blob)
    if len(data) > MAX_FILE_BYTES:
        raise PublishError(
            f"{change.path} is too large to publish through GitHub's API "
            f"(over {MAX_FILE_BYTES // (1024 * 1024)} MB). Remove it from the commits."
        )
    return data


def _as_text(data: bytes) -> str | None:
    """``data`` as the text a JSON request carries unchanged, if it is one."""
    if b"\0" in data:
        return None
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return None


def _mutation_can_make(changes: Sequence[FileChange]) -> bool:
    return not _replaces_folder_or_file(changes) and all(
        "\ufffd" not in change.path
        and (change.status == "D" or change.mode == REGULAR_MODE)
        and (change.status == "A" or change.old_mode == REGULAR_MODE or change.status == "D")
        for change in changes
    )


def _replaces_folder_or_file(changes: Sequence[FileChange]) -> bool:
    """Whether a file takes the place of a folder or the reverse: a list of changes to a tree
    does not say which of the two GitHub applies first."""
    gone = {c.path for c in changes if c.status == "D"}
    made = {c.path for c in changes if c.status != "D"}

    def folders(paths: set[str]) -> set[str]:
        return {str(parent) for path in paths for parent in PurePosixPath(path).parents}

    return bool(gone & folders(made) or made & folders(gone))


def _asked_to_wait(response: httpx.Response) -> float | None:
    if response.status_code not in (403, 429):
        return None
    after = response.headers.get("retry-after", "")
    if not after.isdigit() or float(after) > MAX_WAIT_SECONDS:
        return None
    return float(after)


def _checked(response: httpx.Response) -> dict[str, Any]:
    if response.status_code >= 500:
        raise _UnreachableError(_describe_failure(response))
    if response.status_code not in (200, 201, 204):
        raise PublishError(_describe_failure(response))
    body = response.json() if response.content else {}
    return body if isinstance(body, dict) else {}


def _describe_failure(response: httpx.Response) -> str:
    text = response.text.strip()[:300]
    if response.status_code == 429 or "rate limit" in text.lower():
        return f"GitHub's rate limit is exhausted; wait before publishing again. {text}"
    if response.status_code in (401, 403, 404):
        return (
            f"GitHub answered {response.status_code}: the credential cannot write to this "
            f"repository (the GitHub App needs 'Contents: Read & write'). {text}"
        )
    return f"GitHub answered {response.status_code}: {text}"
