"""GitHub Actions, releases and search: what ``gh run``, ``gh release`` and ``gh search`` do."""

from __future__ import annotations

import re
from typing import Any

from agent_core.tools.clamp import clamp_output
from agent_core.tools.github_client import GithubError, acted_as, page_footer, request
from specifications.interfaces.agent import GithubAccess

ACTIONS_READ = frozenset({"runs", "run_view", "job_logs"})
ACTIONS_WRITE = frozenset({"rerun_failed", "cancel", "dispatch_workflow"})
RELEASES_READ = frozenset({"list", "view"})
RELEASES_WRITE = frozenset({"create", "edit"})
LOG_TAIL_LINES = 300
MAX_FAILURE_LINES = 120
FAILURE_CONTEXT_LINES = 3
_ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")


def plain_log(text: str) -> str:
    """A CI log without its colour codes, which cost the agent context and say nothing."""
    return _ANSI.sub("", text)


# What test runners and Actions print where something failed (go test, goblin, pytest, jest,
# cargo, the runner itself); the tail alone misses a failure printed before the summary.
_FAILURE = re.compile(
    r"--- FAIL|(?:^|\s)FAIL(?:\s|$)|panic:|##\[error\]|Error Trace|\d+ tests? failed|[✗✘]|"
    r"\bFAILED\b|\bfailures?:|AssertionError|error\[E\d+\]"
)


def _run_line(run: dict[str, Any]) -> str:
    return (
        f"run {run.get('id')} [{run.get('conclusion') or run.get('status')}] "
        f"{run.get('name')} on {run.get('head_branch')} ({str(run.get('head_sha', ''))[:8]}, "
        f"{run.get('event')})"
    )


async def runs(access: GithubAccess, slug: str, branch: str | None) -> str:
    params: dict[str, Any] = {"per_page": 15}
    if branch:
        params["branch"] = branch
    data = await request(access, "GET", f"/repos/{slug}/actions/runs", params=params)
    found = data.get("workflow_runs", [])
    return "\n".join(_run_line(r) for r in found) or "No workflow runs found."


async def run_view(access: GithubAccess, slug: str, run_id: int) -> str:
    try:
        run = await request(access, "GET", f"/repos/{slug}/actions/runs/{run_id}")
    except GithubError as err:
        raise GithubError(
            f"{err} A check run ID (from a pull request's checks) is a job ID, not a workflow "
            "run ID: read it with job_logs, or list the branch's runs with runs."
        ) from err
    jobs = await request(
        access, "GET", f"/repos/{slug}/actions/runs/{run_id}/jobs", params={"per_page": 100}
    )
    lines = [_run_line(run)]
    for job in jobs.get("jobs", []):
        failed = [s["name"] for s in job.get("steps", []) if s.get("conclusion") == "failure"]
        tail = f" (failed step: {', '.join(failed)})" if failed else ""
        lines.append(
            f"  job {job.get('id')} [{job.get('conclusion') or job.get('status')}] {job.get('name')}{tail}"
        )
    return "\n".join(lines)


def failure_excerpt(lines: list[str]) -> list[str]:
    """The lines that report a failure, with a little context, from anywhere in the log."""
    keep: set[int] = set()
    for index, line in enumerate(lines):
        if _FAILURE.search(line):
            start = max(0, index - FAILURE_CONTEXT_LINES)
            keep.update(range(start, min(len(lines), index + FAILURE_CONTEXT_LINES + 1)))
    excerpt: list[str] = []
    previous = -2
    for index in sorted(keep)[:MAX_FAILURE_LINES]:
        if index != previous + 1 and excerpt:
            excerpt.append("…")
        excerpt.append(lines[index])
        previous = index
    return excerpt


async def job_logs(access: GithubAccess, slug: str, job_id: int) -> str:
    """Where a job's log reports failures, then its end (where the outcome is summarised)."""
    text = await request(access, "GET", f"/repos/{slug}/actions/jobs/{job_id}/logs", accept="*/*")
    lines = plain_log(str(text or "")).splitlines()
    tail_start = max(0, len(lines) - LOG_TAIL_LINES)
    failures = failure_excerpt(lines[:tail_start])
    parts = []
    if failures:
        parts.append(
            f"[failures reported earlier in the log of job {job_id}]\n" + "\n".join(failures)
        )
    parts.append(
        f"[last {len(lines) - tail_start} of {len(lines)} log lines of job {job_id}]\n"
        + "\n".join(lines[tail_start:])
    )
    return clamp_output("\n\n".join(parts))


async def write_run(access: GithubAccess, slug: str, action: str, fields: dict[str, Any]) -> str:
    if action == "dispatch_workflow":
        workflow, ref = fields.get("workflow"), fields.get("ref")
        if not workflow or not ref:
            raise GithubError("Give the workflow (file name or id) and the ref to run it on.")
        await request(
            access,
            "POST",
            f"/repos/{slug}/actions/workflows/{workflow}/dispatches",
            body={"ref": ref, "inputs": fields.get("inputs") or {}},
        )
        return f"Started workflow {workflow} on {ref}{acted_as(access)}"
    run_id = fields.get("run_id")
    if not run_id:
        raise GithubError("Give the run_id (from runs).")
    suffix = "rerun-failed-jobs" if action == "rerun_failed" else "cancel"
    await request(access, "POST", f"/repos/{slug}/actions/runs/{int(run_id)}/{suffix}")
    verb = "Re-running the failed jobs of" if action == "rerun_failed" else "Cancelled"
    return f"{verb} run {run_id}{acted_as(access)}"


async def releases(access: GithubAccess, slug: str, tag: str | None) -> str:
    if tag:
        release = await request(access, "GET", f"/repos/{slug}/releases/tags/{tag}")
        return f"{release.get('tag_name')}: {release.get('name')}\n" + clamp_output(
            release.get("body") or "", 6000
        )
    found = await request(access, "GET", f"/repos/{slug}/releases", params={"per_page": 15})
    return (
        "\n".join(
            f"{r.get('tag_name')} {r.get('name') or ''} ({str(r.get('published_at') or 'draft')[:10]})"
            for r in found
        )
        or "No releases."
    )


async def write_release(
    access: GithubAccess, slug: str, action: str, fields: dict[str, Any]
) -> str:
    body = {
        key: fields[key]
        for key in ("tag_name", "name", "body", "draft", "prerelease", "target_commitish")
        if fields.get(key) not in (None, "")
    }
    if action == "create":
        if not body.get("tag_name"):
            raise GithubError("Give the tag_name of the release.")
        made = await request(access, "POST", f"/repos/{slug}/releases", body=body)
        return (
            f"Created release {made.get('tag_name')}: {made.get('html_url', '')}{acted_as(access)}"
        )
    tag = fields.get("tag_name")
    if not tag:
        raise GithubError("Give the tag_name of the release to edit.")
    existing = await request(access, "GET", f"/repos/{slug}/releases/tags/{tag}")
    await request(access, "PATCH", f"/repos/{slug}/releases/{existing['id']}", body=body)
    return f"Updated release {tag}{acted_as(access)}"


SEARCH_KINDS = {"code": "/search/code", "issues": "/search/issues", "commits": "/search/commits"}
SEARCH_PER_PAGE = 20
# GitHub serves the first 1,000 results of a search and refuses pages past them.
SEARCH_MAX_RESULTS = 1000


async def search(
    access: GithubAccess, kind: str, query: str, repository: str | None, page: int = 1
) -> str:
    path = SEARCH_KINDS.get(kind)
    if path is None:
        raise GithubError("kind is one of: code, issues, commits.")
    if (page - 1) * SEARCH_PER_PAGE >= SEARCH_MAX_RESULTS:
        raise GithubError(
            f"GitHub serves only the first {SEARCH_MAX_RESULTS} results of a search: "
            "narrow the query instead."
        )
    q = f"{query} repo:{repository}" if repository else query
    data = await request(
        access, "GET", path, params={"q": q, "per_page": SEARCH_PER_PAGE, "page": page}
    )
    items = data.get("items", [])
    total = int(data.get("total_count", len(items)))
    if not items:
        past = f" on page {page} ({total} matches in all)" if page > 1 and total else ""
        return f"No {kind} matched '{q}'{past}."
    if kind == "code":
        lines = [f"{i['repository']['full_name']}:{i.get('path')}" for i in items]
    elif kind == "commits":
        lines = [
            f"{i['repository']['full_name']}@{str(i.get('sha'))[:8]} "
            + " ".join(((i.get("commit") or {}).get("message") or "").split())[:120]
            for i in items
        ]
    else:
        lines = [f"{i.get('html_url')} [{i.get('state')}] {i.get('title')}" for i in items]
    footer = page_footer(
        "matches", page, SEARCH_PER_PAGE, len(lines), min(total, SEARCH_MAX_RESULTS)
    )
    capped = (
        f" ({total} in all; narrow the query to reach the rest)"
        if total > SEARCH_MAX_RESULTS
        else ""
    )
    return "\n".join(lines) + "\n" + footer + capped
