"""Opening a pull request on GitHub for a branch that was just published."""

from __future__ import annotations

import re
from dataclasses import dataclass, replace
from typing import Any

import httpx

from git_engine.publish import AppTokenMinter, PublishError, github_write_credential
from git_engine.redirects import follow_renames
from specifications.interfaces.git import (
    OpenedPullRequest,
    PublishResult,
    PublishSpec,
    PullRequestSpec,
)

API_TIMEOUT_SECONDS = 30.0
# The agent names the target, and it goes into the address a write token is sent to: a "?", a
# third part or ".." would make the request another one than opening a pull request.
_REPOSITORY = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,99}/(?!\.{1,2}$)[A-Za-z0-9_.-]{1,100}")


class _CredentialRefusedError(RuntimeError):
    """GitHub refused the credential, not the pull request."""


async def open_github_pull_request(
    api_url: str,
    published: PublishResult,
    publish: PublishSpec,
    request: PullRequestSpec,
    mint_app_token: AppTokenMinter,
) -> OpenedPullRequest:
    """Open it as the member when ``request`` says so, and with what publishes there when their
    account cannot or was not chosen: the branch is online, a refusal would strand it."""
    target = request.repository or published.repository
    if not _REPOSITORY.fullmatch(target):
        raise RuntimeError(f"'{target[:100]}' is not a repository: name it as owner/name")
    opener = _Opener(api_url.rstrip("/"), target, published, publish, request)
    refused: _CredentialRefusedError | None = None
    if request.token:
        try:
            return await opener.open(request.token)
        except _CredentialRefusedError as err:
            refused = err
    try:
        credential = await github_write_credential(
            target, replace(publish, token=None), mint_app_token
        )
    except PublishError:
        if refused is not None:
            raise refused from None
        raise
    if refused is not None and credential.password == request.token:
        raise refused
    opened = await opener.open(credential.password)
    if refused is None:
        return opened
    who = f"Opened by the GitHub App: your GitHub account cannot open pull requests on {target}."
    return replace(opened, notices=(who,))


@dataclass(frozen=True)
class _Opener:
    api_url: str
    target: str
    published: PublishResult
    publish: PublishSpec
    request: PullRequestSpec

    async def open(self, token: str) -> OpenedPullRequest:
        headers = {
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "Majordome",
        }
        try:
            async with httpx.AsyncClient(
                timeout=API_TIMEOUT_SECONDS, headers=headers, **follow_renames()
            ) as client:
                return await self._open(client)
        except httpx.HTTPError as err:
            raise RuntimeError(f"GitHub could not be reached ({type(err).__name__})") from err

    async def _open(self, client: httpx.AsyncClient) -> OpenedPullRequest:
        base = await self._base(client)
        owner, name = self.published.repository.split("/", 1)
        head = self.published.branch
        body: dict[str, object] = {"title": self.request.title, "body": self.request.body}
        if self.target.lower() != self.published.repository.lower():
            head = f"{owner}:{head}"
            if self.target.split("/", 1)[0].lower() == owner.lower():
                body["head_repo"] = name  # two repositories of one owner: the owner says too little
        response = await client.post(self._url("/pulls"), json={**body, "head": head, "base": base})
        if response.status_code == 422 and "already exists" in response.text:
            found = await client.get(
                self._url("/pulls"),
                params={"state": "open", "head": f"{owner}:{self.published.branch}", "base": base},
            )
            pulls = _answer(found)
            if isinstance(pulls, list) and pulls:
                return OpenedPullRequest(_url_of(pulls[0]), created=False)
        return OpenedPullRequest(_url_of(_answer(response)))

    async def _base(self, client: httpx.AsyncClient) -> str:
        if self.request.base:
            return self.request.base
        if self.target.lower() == self.published.repository.lower():
            return self.published.default_branch or self.publish.default_branch
        parent = _answer(await client.get(self._url("")))
        return str(parent.get("default_branch") or self.publish.default_branch)

    def _url(self, path: str) -> str:
        return f"{self.api_url}/repos/{self.target}{path}"


def _answer(response: httpx.Response) -> Any:
    if response.status_code in (200, 201):
        return response.json()
    said = f"GitHub refused the pull request ({response.status_code}): {response.text[:300]}"
    if response.status_code in (401, 403, 404):
        raise _CredentialRefusedError(said)
    raise RuntimeError(said)


def _url_of(pull: dict[str, Any]) -> str:
    url = str(pull.get("html_url") or "")
    if not url:
        raise RuntimeError("GitHub accepted the pull request but returned no URL")
    return url
