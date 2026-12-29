"""Bitbucket Cloud's pull requests and pipelines as ``ForgeApiProtocol``."""

from __future__ import annotations

import base64
import re
from typing import Any
from urllib.parse import quote

import httpx

from git_engine.forge_http import MAX_PAGES, PAGE_SIZE, call, json_of
from git_engine.gitlab_api import with_unplaced
from specifications.interfaces.automation import marked_comment
from specifications.interfaces.git_host import (
    ChangeDetails,
    CiJob,
    FileChange,
    ForgeError,
    ForgeIssue,
    InlineNote,
    ReviewThread,
    ThreadNote,
)

LIST_SIZE = 20
STATUS_STATES = {"SUCCESSFUL": "success", "FAILED": "failure", "STOPPED": "failure"}
_STEP_RESULTS = {**STATUS_STATES, "ERROR": "failure", "EXPIRED": "failure", "NOT_RUN": "none"}
_CHANGE_STATES = {"open": ["OPEN"], "merged": ["MERGED"], "closed": ["DECLINED", "SUPERSEDED"]}
_DIFF_FILE = re.compile(r"^diff --git ", re.MULTILINE)
_NO_ISSUES = (
    "Bitbucket's own issue tracker is not supported. Use the issue tracker the team works in "
    "(Jira, for example, through its MCP server)."
)


def split_token(secret: str) -> tuple[str, str]:
    """``(e-mail, API token)`` of a member's credential; the e-mail is "" for an access token."""
    email, separator, token = secret.partition(":")
    return (email, token) if separator else ("", secret)


def authorization(secret: str) -> dict[str, str]:
    """An Atlassian API token goes with its account's e-mail; an access token stands alone."""
    if not secret:
        return {}
    email, token = split_token(secret)
    if not email:
        return {"Authorization": f"Bearer {token}"}
    return {"Authorization": "Basic " + base64.b64encode(f"{email}:{token}".encode()).decode()}


def _person(raw: dict[str, Any] | None) -> str:
    person = raw or {}
    return str(person.get("nickname") or person.get("display_name") or "")


def _change(raw: dict[str, Any]) -> ChangeDetails:
    state = str(raw.get("state") or "").lower()
    source = raw.get("source") or {}
    return ChangeDetails(
        number=int(raw["id"]),
        title=str(raw.get("title") or ""),
        state="closed" if state in ("declined", "superseded") else state,
        source_branch=str((source.get("branch") or {}).get("name") or ""),
        target_branch=str(((raw.get("destination") or {}).get("branch") or {}).get("name") or ""),
        author=_person(raw.get("author")),
        description=str(raw.get("description") or ""),
        url=str(((raw.get("links") or {}).get("html") or {}).get("href") or ""),
        head_sha=str((source.get("commit") or {}).get("hash") or ""),
        draft=bool(raw.get("draft")),
    )


def files_of_diff(diff: str) -> list[FileChange]:
    """Each file of a unified diff, with its own part of it."""
    files: list[FileChange] = []
    for part in _DIFF_FILE.split(diff)[1:]:
        header, _, _ = part.partition("\n@@")
        status = "modified"
        for marker, name in (
            ("\nnew file mode", "added"),
            ("\ndeleted file mode", "deleted"),
            ("\nrename to", "renamed"),
        ):
            if marker in header:
                status = name
        first = part.split("\n", 1)[0]
        path = first.rsplit(" b/", 1)[-1].strip().strip('"')
        hunks = part.find("\n@@")
        files.append(FileChange(path, status, part[hunks + 1 :] if hunks >= 0 else ""))
    return files


def _threads(comments: list[dict[str, Any]]) -> list[ReviewThread]:
    """Comments grouped under the one that started the discussion, oldest first."""
    by_id = {int(comment["id"]): comment for comment in comments}

    def root_of(comment: dict[str, Any]) -> int:
        seen: set[int] = set()
        current = comment
        while (parent := (current.get("parent") or {}).get("id")) is not None:
            if int(parent) in seen or int(parent) not in by_id:
                break
            seen.add(int(parent))
            current = by_id[int(parent)]
        return int(current["id"])

    grouped: dict[int, list[dict[str, Any]]] = {}
    for comment in comments:
        if not comment.get("deleted"):
            grouped.setdefault(root_of(comment), []).append(comment)
    threads: list[ReviewThread] = []
    for root_id, members in grouped.items():
        root = by_id[root_id]
        inline = root.get("inline") or {}
        threads.append(
            ReviewThread(
                id=str(root_id),
                notes=tuple(
                    ThreadNote(
                        _person(m.get("user")), str((m.get("content") or {}).get("raw") or "")
                    )
                    for m in members
                ),
                path=str(inline.get("path") or ""),
                line=inline.get("to") or inline.get("from"),
                resolved=bool(root.get("resolution")),
            )
        )
    return threads


class BitbucketApi:
    """Mixed into ``BitbucketHost``, which knows the server's address."""

    api_url: str

    async def _call(
        self, method: str, url: str, token: str, body: Any = None, params: Any = None
    ) -> httpx.Response:
        target = url if url.startswith("http") else f"{self.api_url}{url}"
        return await call(
            "Bitbucket", method, target, headers=authorization(token), params=params, body=body
        )

    async def _request(
        self, method: str, url: str, token: str, body: Any = None, params: Any = None
    ) -> Any:
        return json_of(await self._call(method, url, token, body, params))

    async def _all(self, path: str, token: str, params: dict[str, Any] | None = None) -> list[Any]:
        """Up to ``MAX_PAGES`` pages; a "next" link that leaves the API's address is not followed
        (it would take the credential with it)."""
        items: list[Any] = []
        page = await self._request(
            "GET", path, token, params={"pagelen": PAGE_SIZE, **(params or {})}
        )
        for _ in range(MAX_PAGES):
            items.extend((page or {}).get("values") or [])
            following = str((page or {}).get("next") or "")
            if not following.startswith(f"{self.api_url}/"):
                break
            page = await self._request("GET", following, token)
        return items

    async def may_develop(self, repository: str, author_id: str, token: str) -> bool:
        return False  # no Bitbucket event asks: its comments count on private repositories only

    async def whoami(self, token: str) -> str:
        return _person(await self._request("GET", "/user", token))

    async def read_file(self, repository: str, path: str, ref: str, token: str) -> str:
        repo = f"/repositories/{repository}"
        if not ref:
            found = await self._request("GET", repo, token)
            ref = str((found.get("mainbranch") or {}).get("name") or "main")
        response = await self._call("GET", f"{repo}/src/{quote(ref, safe='')}/{quote(path)}", token)
        try:
            return response.content.decode("utf-8")
        except UnicodeDecodeError as err:
            raise ForgeError(f"{path} is not a text file.") from err

    # -- pull requests ---------------------------------------------------------------------

    def _pr(self, repository: str, number: int) -> str:
        return f"/repositories/{repository}/pullrequests/{number}"

    async def list_changes(
        self, repository: str, state: str, page: int, token: str
    ) -> list[ChangeDetails]:
        states = _CHANGE_STATES.get(state) or [
            s for group in _CHANGE_STATES.values() for s in group
        ]
        found = await self._request(
            "GET",
            f"/repositories/{repository}/pullrequests",
            token,
            params={"state": states, "pagelen": LIST_SIZE, "page": page},
        )
        return [_change(item) for item in (found or {}).get("values") or []]

    async def change(self, repository: str, number: int, token: str) -> ChangeDetails:
        return _change(await self._request("GET", self._pr(repository, number), token))

    async def find_change(self, repository: str, branch: str, token: str) -> ChangeDetails | None:
        quoted = branch.replace("\\", "\\\\").replace('"', '\\"')
        found = await self._request(
            "GET",
            f"/repositories/{repository}/pullrequests",
            token,
            params={
                "q": f'source.branch.name="{quoted}"',
                "state": [s for group in _CHANGE_STATES.values() for s in group],
                "sort": "-updated_on",
                "pagelen": LIST_SIZE,
            },
        )
        changes = [_change(item) for item in (found or {}).get("values") or []]
        return next((c for c in changes if c.state == "open"), changes[0] if changes else None)

    async def conflicted(self, repository: str, number: int, token: str) -> bool | None:
        files = await self._all(f"{self._pr(repository, number)}/diffstat", token)
        return any(item.get("status") == "merge conflict" for item in files)

    async def change_files(self, repository: str, number: int, token: str) -> list[FileChange]:
        response = await self._call("GET", f"{self._pr(repository, number)}/diff", token)
        return files_of_diff(response.text)

    async def threads(self, repository: str, number: int, token: str) -> list[ReviewThread]:
        return _threads(await self._all(f"{self._pr(repository, number)}/comments", token))

    async def _post_comment(
        self, repository: str, number: int, body: str, token: str, **extra: Any
    ) -> dict[str, Any]:
        made = await self._request(
            "POST",
            f"{self._pr(repository, number)}/comments",
            token,
            {"content": {"raw": marked_comment(body)}, **extra},
        )
        return made if isinstance(made, dict) else {}

    async def comment(self, repository: str, number: int, body: str, token: str) -> str:
        made = await self._post_comment(repository, number, body, token)
        return str(((made.get("links") or {}).get("html") or {}).get("href") or "")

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
        unplaced: list[InlineNote] = []
        for note in notes:
            try:
                await self._post_comment(
                    repository,
                    number,
                    note.body,
                    token,
                    inline={"path": note.path, "to": note.line},
                )
            except ForgeError:
                unplaced.append(note)
        text = with_unplaced(body, unplaced)
        if text:
            await self._post_comment(repository, number, text, token)
        verdict = {"approve": "approve", "request_changes": "request-changes"}.get(event)
        if verdict:
            await self._request("POST", f"{self._pr(repository, number)}/{verdict}", token)
        return unplaced

    async def reply(
        self, repository: str, number: int, thread_id: str, body: str, token: str
    ) -> None:
        await self._post_comment(
            repository, number, body, token, parent={"id": _comment_id(thread_id)}
        )

    async def resolve(self, repository: str, number: int, thread_id: str, token: str) -> None:
        path = f"{self._pr(repository, number)}/comments/{_comment_id(thread_id)}/resolve"
        await self._request("POST", path, token)

    async def edit_change(
        self, repository: str, number: int, fields: dict[str, str], token: str
    ) -> None:
        # Bitbucket replaces the pull request: a title left out would be refused.
        current = await self.change(repository, number, token)
        body: dict[str, Any] = {"title": fields.get("title") or current.title}
        if "body" in fields:
            body["description"] = fields["body"]
        if "base" in fields:
            body["destination"] = {"branch": {"name": fields["base"]}}
        await self._request("PUT", self._pr(repository, number), token, body)

    async def merge(self, repository: str, number: int, squash: bool, token: str) -> None:
        strategy = "squash" if squash else "merge_commit"
        await self._request(
            "POST", f"{self._pr(repository, number)}/merge", token, {"merge_strategy": strategy}
        )

    async def close(self, repository: str, number: int, token: str) -> None:
        await self._request("POST", f"{self._pr(repository, number)}/decline", token)

    # -- pipelines -------------------------------------------------------------------------

    async def statuses(self, repository: str, sha: str, token: str) -> list[dict[str, Any]]:
        path = f"/repositories/{repository}/commit/{quote(sha, safe='')}/statuses"
        return await self._all(path, token)

    async def jobs(self, repository: str, sha: str, token: str) -> list[CiJob]:
        """The steps of the commit's latest pipeline, else the results other CIs reported."""
        base = f"/repositories/{repository}/pipelines"
        found = await self._request(
            "GET",
            f"{base}/",
            token,
            params={"target.commit.hash": sha, "sort": "-created_on", "pagelen": 1},
        )
        runs = (found or {}).get("values") or []
        if not runs:
            return [
                CiJob(
                    "",
                    str(status.get("name") or status.get("key") or ""),
                    STATUS_STATES.get(str(status.get("state")), "pending"),
                    str(status.get("url") or ""),
                )
                for status in await self.statuses(repository, sha, token)
            ]
        run = str(runs[0]["uuid"])
        steps = await self._all(f"{base}/{quote(run, safe='')}/steps/", token)
        return [
            CiJob(f"{run}/{step['uuid']}", str(step.get("name") or "step"), _step_state(step))
            for step in steps
        ]

    async def job_log(self, repository: str, job_id: str, token: str) -> str:
        run, _, step = job_id.partition("/")
        if not step:
            raise ForgeError("Give the job id `jobs` lists (a pipeline and its step).")
        path = (
            f"/repositories/{repository}/pipelines/{quote(run, safe='')}"
            f"/steps/{quote(step, safe='')}/log"
        )
        return (await self._call("GET", path, token)).text

    async def retry_job(self, repository: str, job_id: str, token: str) -> None:
        raise ForgeError(
            "Bitbucket cannot re-run a step through its API: push a commit, or ask the person to "
            "re-run it in Bitbucket."
        )

    # -- issues ----------------------------------------------------------------------------

    async def list_issues(
        self, repository: str, state: str, query: str, token: str
    ) -> list[ForgeIssue]:
        raise ForgeError(_NO_ISSUES)

    async def issue(self, repository: str, number: int, token: str) -> ForgeIssue:
        raise ForgeError(_NO_ISSUES)

    async def create_issue(
        self, repository: str, title: str, body: str, labels: list[str], token: str
    ) -> ForgeIssue:
        raise ForgeError(_NO_ISSUES)

    async def comment_issue(self, repository: str, number: int, body: str, token: str) -> None:
        raise ForgeError(_NO_ISSUES)

    async def set_issue_state(self, repository: str, number: int, open_: bool, token: str) -> None:
        raise ForgeError(_NO_ISSUES)


def _comment_id(thread_id: str) -> int:
    if not thread_id.isdigit():
        raise ForgeError("Give the thread id `threads` lists.")
    return int(thread_id)


def _step_state(step: dict[str, Any]) -> str:
    state = step.get("state") or {}
    if state.get("name") != "COMPLETED":
        return "pending"
    return _STEP_RESULTS.get(str((state.get("result") or {}).get("name")), "none")
