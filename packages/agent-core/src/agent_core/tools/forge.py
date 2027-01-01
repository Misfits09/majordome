"""Change requests, CI and issues on the forges besides GitHub, as text the agent reads.

One set of tools for every such forge (GitLab, Bitbucket): the repository's URL says which one,
and ``ForgeApiProtocol`` hides how it works. Every result is bounded here.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from agent_core.tools.clamp import clamp_output
from agent_core.tools.diff_pages import FileDiff, diff_page, file_diff
from agent_core.tools.github_ci import plain_log
from agent_core.tools.offload import REVIEW_PAGE_CHARS, result_room
from specifications.interfaces.git_host import (
    ChangeDetails,
    ForgeAccess,
    ForgeApiProtocol,
    ForgeError,
    ForgeIssue,
    InlineNote,
)

FORGE_TOOLS = frozenset({"forge_change_request", "forge_ci", "forge_issues", "forge_read_file"})
CHANGE_READ_ACTIONS = frozenset({"list", "view", "diff", "checks", "threads"})
CI_READ_ACTIONS = frozenset({"jobs", "job_log"})
ISSUE_READ_ACTIONS = frozenset({"list", "view"})
# Actions whose text is ``body``; "edit" takes the new description from it as well.
_BODY_TEXT_ACTIONS = frozenset({"comment", "review", "reply"})
REVIEW_EVENTS = ("comment", "approve", "request_changes")

MAX_FILES_LISTED = 200
# The fewest items at which a forge's list may have been cut by the platform's page limit.
LIST_CAP = 250
MAX_THREADS = 50
MAX_NOTES_PER_THREAD = 20
MAX_JOBS = 100
MAX_REVIEW_NOTES = 50
DESCRIPTION_CHARS = 4000
NOTE_CHARS = 400
ISSUE_NOTES = 5
LOG_CHARS = 12_000
FILE_CHARS = 12_000


@dataclass(frozen=True)
class ForgeTarget:
    """A repository on a forge and the credential of this turn there."""

    forge: ForgeApiProtocol
    repository: str
    access: ForgeAccess

    @property
    def token(self) -> str:
        return self.access.token

    @property
    def acted(self) -> str:
        return f" (as {self.access.actor})" if self.access.actor else ""


def _one_line(text: str, limit: int) -> str:
    flat = " ".join(text.split())
    return flat if len(flat) <= limit else f"{flat[: limit - 1]}…"


def _change_line(change: ChangeDetails) -> str:
    draft = " draft" if change.draft else ""
    return (
        f"#{change.number} [{change.state}{draft}] {_one_line(change.title, 200)} "
        f"({change.source_branch} -> {change.target_branch}; by {change.author or '?'})"
    )


def required(fields: dict[str, Any], key: str) -> str:
    value = str(fields.get(key) or "").strip()
    if not value:
        raise ForgeError(f"'{key}' is required for this action.")
    return value


def check_single_body_use(actions: Sequence[str]) -> None:
    """Refuse a call where ``body`` would be both the new description and a comment's text."""
    clash = _BODY_TEXT_ACTIONS.intersection(actions)
    if "edit" in actions and clash:
        raise ForgeError(
            "`body` would be both the new description (edit) and the text of "
            f"{', '.join(sorted(clash))}: make them in two calls. Nothing was changed."
        )


# -- change requests -------------------------------------------------------------------------


async def list_changes(target: ForgeTarget, state: str, page: int) -> str:
    found = await target.forge.list_changes(target.repository, state, page, target.token)
    if not found:
        return f"No {state} pull or merge requests in {target.repository} on page {page}."
    return "\n".join(_change_line(c) for c in found) + f"\n[page {page}; page={page + 1} for more]"


async def view(target: ForgeTarget, number: int) -> str:
    change = await target.forge.change(target.repository, number, target.token)
    files = await target.forge.change_files(target.repository, number, target.token)
    listed = [f"{f.status}  {f.path}" for f in files[:MAX_FILES_LISTED]]
    if len(files) > MAX_FILES_LISTED:
        listed.append(f"... and {len(files) - MAX_FILES_LISTED} more files")
    return clamp_output(
        "\n".join(
            [
                _change_line(change),
                change.url,
                f"{len(files)} files changed:",
                *listed,
                clamp_output(change.description.strip() or "(no description)", DESCRIPTION_CHARS),
            ]
        )
    )


async def diff(target: ForgeTarget, number: int, page: int, file: str | None = None) -> str:
    changed = await target.forge.change_files(target.repository, number, target.token)
    files = [FileDiff(f.path, f.status, f.patch or "") for f in changed]
    if file:
        return file_diff(number, files, file, page)
    return diff_page(number, files, page) + _maybe_incomplete(len(files), "files")


def _maybe_incomplete(listed: int, noun: str) -> str:
    """Said when a forge's list reached the most the platform reads of one."""
    return f"\n(The list of {noun} may be incomplete.)" if listed >= LIST_CAP else ""


async def checks(target: ForgeTarget, number: int) -> str:
    change = await target.forge.change(target.repository, number, target.token)
    return await jobs(target, change.head_sha)


async def threads(target: ForgeTarget, number: int) -> str:
    found = await target.forge.threads(target.repository, number, target.token)
    if not found:
        return f"No discussions on #{number}."
    # Open ones first: they are what is left to answer when the list is cut.
    ordered = sorted(found, key=lambda thread: thread.resolved)
    blocks = []
    for thread in ordered[:MAX_THREADS]:
        where = f" {thread.path}:{thread.line}" if thread.path else ""
        head = f"thread {thread.id} [{'resolved' if thread.resolved else 'open'}]{where}"
        notes = [
            f"  {note.author or '?'}: {_one_line(note.body, NOTE_CHARS)}"
            for note in thread.notes[-MAX_NOTES_PER_THREAD:]
        ]
        if len(thread.notes) > MAX_NOTES_PER_THREAD:
            notes.insert(0, f"  [{len(thread.notes) - MAX_NOTES_PER_THREAD} earlier not shown]")
        blocks.append("\n".join([head, *notes]))
    if len(found) > MAX_THREADS:
        blocks.append(f"... and {len(found) - MAX_THREADS} more")
    return clamp_output("\n".join(blocks), max_bytes=REVIEW_PAGE_CHARS - 500) + _maybe_incomplete(
        len(found), "discussions"
    )


async def change_write(
    target: ForgeTarget, number: int, action: str, fields: dict[str, Any]
) -> str:
    """One change to a pull or merge request; what happened and who did it."""
    done = await _CHANGE_WRITES[action](target, number, fields)
    return f"{done}{target.acted}"


async def _comment(t: ForgeTarget, number: int, f: dict[str, Any]) -> str:
    url = await t.forge.comment(t.repository, number, required(f, "body"), t.token)
    return f"Commented on #{number}: {url}"


async def _reply(t: ForgeTarget, number: int, f: dict[str, Any]) -> str:
    thread = required(f, "thread_id")
    await t.forge.reply(t.repository, number, thread, required(f, "body"), t.token)
    return f"Replied in thread {thread} on #{number}"


async def _resolve(t: ForgeTarget, number: int, f: dict[str, Any]) -> str:
    thread = required(f, "thread_id")
    await t.forge.resolve(t.repository, number, thread, t.token)
    return f"Resolved thread {thread} on #{number}"


async def _review(t: ForgeTarget, number: int, f: dict[str, Any]) -> str:
    return await submit_review(
        t,
        number,
        event=str(f.get("event") or "comment"),
        body=str(f.get("body") or ""),
        notes=list(f.get("review_comments") or []),
    )


async def submit_review(
    target: ForgeTarget, number: int, *, event: str, body: str, notes: list[dict[str, Any]]
) -> str:
    """Post one review with its inline comments (a mission's delivery uses it too)."""
    if event not in REVIEW_EVENTS:
        raise ForgeError(f"The review event is one of: {', '.join(REVIEW_EVENTS)}.")
    inline = [
        InlineNote(str(n["path"]), int(n["line"]), str(n["body"])[:4000])
        for n in notes[:MAX_REVIEW_NOTES]
    ]
    if not body.strip() and not inline and event != "approve":
        raise ForgeError("Give the review a body or inline comments.")
    unplaced = await target.forge.review(
        target.repository, number, event=event, body=body, notes=inline, token=target.token
    )
    placed = len(inline) - len(unplaced)
    moved = (
        f"; {len(unplaced)} on lines the diff does not change went into its text"
        if unplaced
        else ""
    )
    return f"Submitted a {event.replace('_', ' ')} review on #{number}, {placed} inline{moved}"


async def _edit(t: ForgeTarget, number: int, f: dict[str, Any]) -> str:
    changed = {key: str(f[key]) for key in ("title", "body", "base") if f.get(key)}
    if not changed:
        raise ForgeError("Nothing to change: give a title, a body or a base branch.")
    await t.forge.edit_change(t.repository, number, changed, t.token)
    return f"Updated #{number} ({', '.join(changed)})"


async def _close(t: ForgeTarget, number: int, f: dict[str, Any]) -> str:
    await t.forge.close(t.repository, number, t.token)
    return f"Closed #{number}"


async def _merge(t: ForgeTarget, number: int, f: dict[str, Any]) -> str:
    method = str(f.get("merge_method") or "squash")
    if method not in ("squash", "merge"):
        raise ForgeError("merge_method is one of: squash, merge.")
    await t.forge.merge(t.repository, number, method == "squash", t.token)
    return f"Merged #{number} ({method})"


_CHANGE_WRITES = {
    "comment": _comment,
    "reply": _reply,
    "resolve": _resolve,
    "review": _review,
    "edit": _edit,
    "close": _close,
    "merge": _merge,
}


# -- CI --------------------------------------------------------------------------------------


async def jobs(target: ForgeTarget, sha: str) -> str:
    found = await target.forge.jobs(target.repository, sha, target.token)
    if not found:
        return f"No CI reported on {sha[:8]} yet."
    failing = [job for job in found if job.state == "failure"]
    hint = " Use forge_ci job_log on a failing job to see why." if failing else ""
    # Failures first: they are what is left when the list is cut.
    ordered = [*failing, *(job for job in found if job.state != "failure")]
    lines = [
        f"{job.state}  {job.name}" + (f"  (job {job.id})" if job.id else f"  {job.url}")
        for job in ordered[:MAX_JOBS]
    ]
    return f"CI on {sha[:8]}: {len(found)} jobs, {len(failing)} failing.{hint}\n" + "\n".join(lines)


async def job_log(target: ForgeTarget, job_id: str) -> str:
    """The end of a job's log, where failures are."""
    text = plain_log(await target.forge.job_log(target.repository, job_id, target.token))
    if len(text) <= LOG_CHARS:
        return text or "(the log is empty)"
    return f"[... {len(text) - LOG_CHARS} earlier characters left out]\n{text[-LOG_CHARS:]}"


async def retry_job(target: ForgeTarget, job_id: str) -> str:
    await target.forge.retry_job(target.repository, job_id, target.token)
    return f"Re-running job {job_id}{target.acted}"


# -- issues and files ------------------------------------------------------------------------


def _issue_line(issue: ForgeIssue) -> str:
    labels = ", ".join(issue.labels) or "no labels"
    return (
        f"#{issue.number} [{issue.state}] {_one_line(issue.title, 200)} "
        f"({labels}; by {issue.author or '?'})"
    )


async def list_issues(target: ForgeTarget, state: str, query: str) -> str:
    found = await target.forge.list_issues(target.repository, state, query, target.token)
    if not found:
        return f"No {state} issues matched in {target.repository}."
    return "\n".join(_issue_line(issue) for issue in found)


async def view_issue(target: ForgeTarget, number: int) -> str:
    issue = await target.forge.issue(target.repository, number, target.token)
    lines = [
        _issue_line(issue),
        issue.url,
        clamp_output(issue.body.strip() or "(no description)", DESCRIPTION_CHARS),
    ]
    lines += [
        f"--- {note.author}: {clamp_output(note.body.strip(), 600)}"
        for note in issue.notes[-ISSUE_NOTES:]
    ]
    return "\n".join(lines)


async def write_issue(
    target: ForgeTarget, action: str, number: int | None, fields: dict[str, Any]
) -> str:
    repository, token = target.repository, target.token
    if action == "create":
        made = await target.forge.create_issue(
            repository,
            required(fields, "title"),
            str(fields.get("body") or ""),
            [str(label) for label in fields.get("labels") or []],
            token,
        )
        return f"Opened issue #{made.number}: {made.url}{target.acted}"
    if number is None:
        raise ForgeError("Give the issue number.")
    if action == "comment":
        await target.forge.comment_issue(repository, number, required(fields, "body"), token)
        return f"Commented on issue #{number}{target.acted}"
    await target.forge.set_issue_state(repository, number, action == "reopen", token)
    return f"{'Reopened' if action == 'reopen' else 'Closed'} issue #{number}{target.acted}"


async def read_file(target: ForgeTarget, path: str, ref: str) -> str:
    clean = path.strip().strip("/")
    if not clean or ".." in clean.split("/"):
        raise ForgeError("Give a file path inside the repository, without '..'.")
    text = await target.forge.read_file(target.repository, clean, ref, target.token)
    return f"{target.repository}:{clean}\n{clamp_output(text, max_bytes=result_room(FILE_CHARS))}"
