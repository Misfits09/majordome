"""GitLab's merge requests, pipelines and issues as ``ForgeApiProtocol``."""

from __future__ import annotations

import base64
import binascii
import logging
import re
from typing import Any
from urllib.parse import quote

import httpx

from git_engine.forge_http import MAX_PAGES, call, json_of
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

logger = logging.getLogger(__name__)

PER_PAGE = 100
# GitLab's access level of a Developer, the lowest that may push.
DEVELOPER_ACCESS = 30
LIST_SIZE = 20
JOB_STATES = {
    "success": "success",
    "failed": "failure",
    "canceled": "failure",
    "skipped": "none",
    "manual": "none",
}
_CHANGE_STATES = {"open": "opened", "merged": "merged", "closed": "closed"}
# What the runner writes around the job's own output: when and on which stream each line was
# written ("2026-12-13T09:56:24.070100Z 01O "), and where a folded section starts and ends.
_LINE_STAMP = re.compile(r"^\d{4}-\d\d-\d\dT[\d:.]+Z \d\d[OE][+ ]?", re.M)
_SECTION = re.compile(r"section_(?:start|end):\d+:[^\r\n]*\r(?:\x1b\[0K)?")


def _job_state(job: dict[str, Any]) -> str:
    status = str(job.get("status"))
    # A manual job the pipeline waits for has not passed: somebody still has to approve it.
    if status == "manual" and job.get("allow_failure") is False:
        return "pending"
    return JOB_STATES.get(status, "pending")


def _ci_job(job: dict[str, Any], job_id: str) -> CiJob:
    downstream = job.get("downstream_pipeline") or {}
    return CiJob(
        id=job_id,
        name=f"{job.get('stage')}/{job.get('name')}",
        state=_job_state(job),
        url=str(downstream.get("web_url") or job.get("web_url") or ""),
    )


def _plain_trace(text: str) -> str:
    lines = _SECTION.sub("", _LINE_STAMP.sub("", text)).splitlines()
    return "\n".join(line for line in lines if line.strip())


def _project(repository: str) -> str:
    return f"/projects/{quote(repository, safe='')}"


def _author(item: dict[str, Any]) -> str:
    return str((item.get("author") or {}).get("username") or "")


def _notes(raw: list[dict[str, Any]]) -> tuple[ThreadNote, ...]:
    """What people wrote: GitLab's own notes ("changed the description") are left out."""
    return tuple(
        ThreadNote(_author(note), str(note.get("body") or ""))
        for note in raw
        if not note.get("system")
    )


def _change(raw: dict[str, Any]) -> ChangeDetails:
    state = "open" if raw.get("state") == "opened" else str(raw.get("state") or "")
    return ChangeDetails(
        number=int(raw["iid"]),
        title=str(raw.get("title") or ""),
        state=state,
        source_branch=str(raw.get("source_branch") or ""),
        target_branch=str(raw.get("target_branch") or ""),
        author=_author(raw),
        description=str(raw.get("description") or ""),
        url=str(raw.get("web_url") or ""),
        head_sha=str(raw.get("sha") or ""),
        draft=bool(raw.get("draft")),
    )


def _file(raw: dict[str, Any]) -> FileChange:
    status = next(
        (
            name
            for name, flag in (
                ("added", "new_file"),
                ("deleted", "deleted_file"),
                ("renamed", "renamed_file"),
            )
            if raw.get(flag)
        ),
        "modified",
    )
    path = raw.get("old_path") if status == "deleted" else raw.get("new_path")
    return FileChange(str(path or ""), status, str(raw.get("diff") or ""))


def _thread(raw: dict[str, Any]) -> ReviewThread | None:
    notes = raw.get("notes") or []
    written = _notes(notes)
    if not written:
        return None
    position = notes[0].get("position") or {}
    resolvable = [note for note in notes if note.get("resolvable")]
    return ReviewThread(
        id=str(raw.get("id") or ""),
        notes=written,
        path=str(position.get("new_path") or ""),
        line=position.get("new_line") or position.get("old_line"),
        resolved=bool(resolvable) and all(note.get("resolved") for note in resolvable),
    )


def _issue(raw: dict[str, Any], notes: tuple[ThreadNote, ...] = ()) -> ForgeIssue:
    return ForgeIssue(
        number=int(raw["iid"]),
        title=str(raw.get("title") or ""),
        state="open" if raw.get("state") == "opened" else str(raw.get("state") or ""),
        author=_author(raw),
        labels=tuple(str(label) for label in raw.get("labels") or []),
        body=str(raw.get("description") or ""),
        url=str(raw.get("web_url") or ""),
        notes=notes,
    )


class GitLabApi:
    """Mixed into ``GitLabHost``, which knows the server's address."""

    api_url: str

    async def _call(
        self,
        method: str,
        path: str,
        token: str,
        body: dict[str, Any] | None = None,
        params: dict[str, Any] | None = None,
    ) -> httpx.Response:
        # A bearer token, not PRIVATE-TOKEN: httpx drops it when a log redirects to a storage host.
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        if method == "POST" and path.endswith(("/notes", "/discussions")) and body:
            body = {**body, "body": marked_comment(str(body.get("body") or ""))}
        return await call(
            "GitLab", method, f"{self.api_url}{path}", headers=headers, params=params, body=body
        )

    async def _request(
        self,
        method: str,
        path: str,
        token: str,
        body: dict[str, Any] | None = None,
        params: dict[str, Any] | None = None,
    ) -> Any:
        return json_of(await self._call(method, path, token, body, params))

    async def _all(self, path: str, token: str) -> list[Any]:
        items: list[Any] = []
        for page in range(1, MAX_PAGES + 1):
            batch = await self._request(
                "GET", path, token, params={"per_page": PER_PAGE, "page": page}
            )
            items.extend(batch or [])
            if len(batch or []) < PER_PAGE:
                break
        return items

    async def whoami(self, token: str) -> str:
        return str((await self._request("GET", "/user", token)).get("username") or "")

    async def may_develop(self, repository: str, author_id: str, token: str) -> bool:
        if not (token and author_id.isdigit()):
            return False
        project = quote(repository, safe="")
        try:
            member = await self._request(
                "GET", f"/projects/{project}/members/all/{author_id}", token
            )
            return int(member["access_level"]) >= DEVELOPER_ACCESS
        except (ForgeError, KeyError, TypeError, ValueError) as err:
            logger.info("GitLab did not confirm user %s on %s: %s", author_id, repository, err)
            return False

    async def read_file(self, repository: str, path: str, ref: str, token: str) -> str:
        raw = await self._request(
            "GET",
            f"{_project(repository)}/repository/files/{quote(path, safe='')}",
            token,
            params={"ref": ref or "HEAD"},
        )
        try:
            return base64.b64decode(raw.get("content") or "").decode("utf-8")
        except (binascii.Error, UnicodeDecodeError) as err:
            raise ForgeError(f"{path} is not a text file.") from err

    # -- merge requests --------------------------------------------------------------------

    async def list_changes(
        self, repository: str, state: str, page: int, token: str
    ) -> list[ChangeDetails]:
        found = await self._request(
            "GET",
            f"{_project(repository)}/merge_requests",
            token,
            params={"state": _CHANGE_STATES.get(state, "all"), "per_page": LIST_SIZE, "page": page},
        )
        return [_change(item) for item in found or []]

    def _mr(self, repository: str, number: int) -> str:
        return f"{_project(repository)}/merge_requests/{number}"

    async def change(self, repository: str, number: int, token: str) -> ChangeDetails:
        return _change(await self._request("GET", self._mr(repository, number), token))

    async def find_change(self, repository: str, branch: str, token: str) -> ChangeDetails | None:
        found = await self._request(
            "GET",
            f"{_project(repository)}/merge_requests",
            token,
            params={"source_branch": branch, "state": "all", "per_page": LIST_SIZE},
        )
        changes = [_change(item) for item in found or []]
        return next((c for c in changes if c.state == "open"), changes[0] if changes else None)

    async def conflicted(self, repository: str, number: int, token: str) -> bool | None:
        raw = await self._request(
            "GET",
            self._mr(repository, number),
            token,
            # GitLab only works this out again when somebody asks.
            params={"with_merge_status_recheck": "true"},
        )
        if str(raw.get("merge_status")) in ("unchecked", "checking", "cannot_be_merged_recheck"):
            return None
        return bool(raw.get("has_conflicts"))

    async def change_files(self, repository: str, number: int, token: str) -> list[FileChange]:
        return [_file(f) for f in await self._all(f"{self._mr(repository, number)}/diffs", token)]

    async def threads(self, repository: str, number: int, token: str) -> list[ReviewThread]:
        raw = await self._all(f"{self._mr(repository, number)}/discussions", token)
        return [thread for item in raw if (thread := _thread(item)) is not None]

    async def comment(self, repository: str, number: int, body: str, token: str) -> str:
        made = await self._request(
            "POST", f"{self._mr(repository, number)}/notes", token, {"body": body}
        )
        url = (await self.change(repository, number, token)).url
        return f"{url}#note_{made.get('id')}"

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
        mr = self._mr(repository, number)
        unplaced: list[InlineNote] = []
        refs = (await self._request("GET", mr, token)).get("diff_refs") or {} if notes else {}
        for note in notes:
            position = {
                "position_type": "text",
                "base_sha": refs.get("base_sha"),
                "start_sha": refs.get("start_sha"),
                "head_sha": refs.get("head_sha"),
                "new_path": note.path,
                "old_path": note.path,
                "new_line": note.line,
            }
            try:
                await self._request(
                    "POST", f"{mr}/discussions", token, {"body": note.body, "position": position}
                )
            except ForgeError:
                # A line the diff does not change: GitLab has nowhere to put it.
                unplaced.append(note)
        # GitLab's API has no "request changes" verdict: the review says it.
        text = f"**Changes requested.** {body}".strip() if event == "request_changes" else body
        text = with_unplaced(text, unplaced)
        if text:
            await self._request("POST", f"{mr}/notes", token, {"body": text})
        if event == "approve":
            await self._request("POST", f"{mr}/approve", token)
        return unplaced

    async def reply(
        self, repository: str, number: int, thread_id: str, body: str, token: str
    ) -> None:
        path = f"{self._mr(repository, number)}/discussions/{quote(thread_id, safe='')}/notes"
        await self._request("POST", path, token, {"body": body})

    async def resolve(self, repository: str, number: int, thread_id: str, token: str) -> None:
        path = f"{self._mr(repository, number)}/discussions/{quote(thread_id, safe='')}"
        await self._request("PUT", path, token, {"resolved": True})

    async def edit_change(
        self, repository: str, number: int, fields: dict[str, str], token: str
    ) -> None:
        names = {"title": "title", "body": "description", "base": "target_branch"}
        await self._request(
            "PUT",
            self._mr(repository, number),
            token,
            {names[key]: value for key, value in fields.items()},
        )

    async def merge(self, repository: str, number: int, squash: bool, token: str) -> None:
        # The head just read: a commit pushed meanwhile makes GitLab refuse instead of merging
        # something nobody looked at.
        sha = (await self.change(repository, number, token)).head_sha
        await self._request(
            "PUT",
            f"{self._mr(repository, number)}/merge",
            token,
            {"squash": squash, "sha": sha},
        )

    async def close(self, repository: str, number: int, token: str) -> None:
        await self._request("PUT", self._mr(repository, number), token, {"state_event": "close"})

    # -- pipelines -------------------------------------------------------------------------

    async def jobs(self, repository: str, sha: str, token: str) -> list[CiJob]:
        project = _project(repository)
        pipelines = await self._request(
            "GET", f"{project}/pipelines", token, params={"sha": sha, "per_page": 1}
        )
        if not pipelines:
            return []
        pipeline = pipelines[0]
        path = f"{project}/pipelines/{pipeline['id']}"
        found = await self._all(f"{path}/jobs", token)
        # Trigger jobs (child and multi-project pipelines) are listed apart; their ids are not
        # job ids, so no log or retry is offered for them.
        bridges = await self._all(f"{path}/bridges", token)
        jobs = [_ci_job(job, str(job["id"])) for job in found]
        jobs += [_ci_job(bridge, "") for bridge in bridges]
        state = JOB_STATES.get(str(pipeline.get("status")), "pending")
        # Not every job was read, or none says why the pipeline has not passed: its own status
        # speaks (a refused configuration, for one, fails before it has any job).
        unexplained = state in ("failure", "pending") and not any(
            job.state in ("failure", state) for job in jobs
        )
        if unexplained or max(len(found), len(bridges)) >= MAX_PAGES * PER_PAGE:
            jobs.insert(0, CiJob("", "pipeline", state, str(pipeline.get("web_url") or "")))
        return jobs

    async def job_log(self, repository: str, job_id: str, token: str) -> str:
        path = f"{_project(repository)}/jobs/{quote(job_id, safe='')}/trace"
        return _plain_trace((await self._call("GET", path, token)).text)

    async def retry_job(self, repository: str, job_id: str, token: str) -> None:
        path = f"{_project(repository)}/jobs/{quote(job_id, safe='')}/retry"
        await self._request("POST", path, token)

    # -- issues ----------------------------------------------------------------------------

    async def list_issues(
        self, repository: str, state: str, query: str, token: str
    ) -> list[ForgeIssue]:
        params: dict[str, Any] = {"per_page": LIST_SIZE, "order_by": "updated_at"}
        if state in ("open", "closed"):
            params["state"] = "opened" if state == "open" else "closed"
        if query:
            params["search"] = query
        found = await self._request("GET", f"{_project(repository)}/issues", token, params=params)
        return [_issue(item) for item in found or []]

    async def issue(self, repository: str, number: int, token: str) -> ForgeIssue:
        path = f"{_project(repository)}/issues/{number}"
        raw = await self._request("GET", path, token)
        newest_first = await self._all(f"{path}/notes", token)
        return _issue(raw, _notes(newest_first[::-1]))

    async def create_issue(
        self, repository: str, title: str, body: str, labels: list[str], token: str
    ) -> ForgeIssue:
        fields = {"title": title, "description": body, "labels": ",".join(labels)}
        return _issue(await self._request("POST", f"{_project(repository)}/issues", token, fields))

    async def comment_issue(self, repository: str, number: int, body: str, token: str) -> None:
        path = f"{_project(repository)}/issues/{number}/notes"
        await self._request("POST", path, token, {"body": body})

    async def set_issue_state(self, repository: str, number: int, open_: bool, token: str) -> None:
        path = f"{_project(repository)}/issues/{number}"
        await self._request("PUT", path, token, {"state_event": "reopen" if open_ else "close"})


def with_unplaced(text: str, unplaced: list[InlineNote]) -> str:
    """The review's text, with the comments the forge would not place on a line."""
    if not unplaced:
        return text
    listed = "\n".join(f"- `{note.path}:{note.line}` {note.body}" for note in unplaced)
    return f"{text}\n\n{listed}".strip()
