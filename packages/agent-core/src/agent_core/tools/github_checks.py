"""What CI says about one commit on GitHub, read the same way by the checks tool, a CI wait and
a CI webhook: check runs and commit statuses, plus the suites and workflow runs that failed or
wait without having created a check run."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal

from agent_core.tools import github_client
from specifications.interfaces.agent import GithubAccess

# Only these count as passed; any other conclusion of a finished run is a failure.
PASSING = frozenset({"success", "neutral", "skipped"})
MAX_CHECK_PAGES = 10
STATUSES_UNREAD = (
    "Commit statuses could not be read (needs the Commit statuses: Read permission): "
    "CI reported that way is not counted."
)

CheckState = Literal["passed", "failed", "pending"]


@dataclass(frozen=True)
class Check:
    name: str
    state: CheckState
    # The conclusion, or the status while unfinished.
    detail: str
    url: str = ""
    # The check run's id, which its job's log is read with; None for anything else.
    id: int | None = None


@dataclass(frozen=True)
class CommitChecks:
    checks: tuple[Check, ...]
    # False when GitHub holds more results than were read.
    complete: bool = True
    # False when the credential may not read commit statuses.
    statuses_read: bool = True

    @property
    def failed(self) -> list[str]:
        return [check.name for check in self.checks if check.state == "failed"]

    @property
    def pending(self) -> bool:
        return not self.complete or any(check.state == "pending" for check in self.checks)


def _run(item: dict[str, Any], name: str, check_run: int | None = None) -> Check:
    url = str(item.get("html_url") or "")
    status = str(item.get("status") or "")
    if status != "completed" and (status or not item.get("conclusion")):
        return Check(name, "pending", status or "queued", url, check_run)
    conclusion = str(item.get("conclusion") or "unknown")
    result: CheckState = "passed" if conclusion in PASSING else "failed"
    return Check(name, result, conclusion, url, check_run)


def _status(item: dict[str, Any]) -> Check:
    state = str(item.get("state") or "pending")
    result: CheckState = (
        "passed" if state == "success" else "pending" if state == "pending" else "failed"
    )
    return Check(
        str(item.get("context") or "unnamed"), result, state, str(item.get("target_url") or "")
    )


async def _all(access: GithubAccess, path: str, key: str, **params: Any) -> tuple[list[Any], bool]:
    """Every item of a ``{total_count, <key>: [...]}`` listing, and whether that is all."""
    found: list[Any] = []
    for page in range(1, MAX_CHECK_PAGES + 1):
        data = await github_client.request(
            access, "GET", path, params={**params, "per_page": 100, "page": page}
        )
        batch = (data or {}).get(key) or []
        found.extend(batch)
        if len(batch) < 100:
            return found, True
    return found, False


async def _statuses(access: GithubAccess, commit: str) -> tuple[list[Any], bool] | None:
    """``None`` when the credential may not read commit statuses: an App's permission of its
    own, which must not take the check runs with it."""
    try:
        return await _all(access, f"{commit}/status", "statuses")
    except github_client.GithubError as err:
        if err.denied:
            return None
        raise


async def _workflow_runs(access: GithubAccess, repo: str, sha: str) -> list[Any] | None:
    """``None`` when the credential may not read Actions."""
    try:
        runs, _ = await _all(access, f"/repos/{repo}/actions/runs", "workflow_runs", head_sha=sha)
    except github_client.GithubError as err:
        if err.denied:
            return None
        raise
    return runs


def _replaced(workflows: list[Any]) -> list[Any]:
    """Runs cancelled for another of the same workflow (two triggers of one push): their
    result is the other's."""
    others = {w.get("name") for w in workflows if w.get("conclusion") != "cancelled"}
    return [w for w in workflows if w.get("conclusion") == "cancelled" and w.get("name") in others]


def _without_check_runs(suites: list[Any], workflows: list[Any] | None) -> list[Check]:
    """Suites that failed, or are still to run, without a check run to say so."""
    replaced = {w.get("check_suite_id") for w in _replaced(workflows or [])} - {None}
    extra: list[Check] = []
    for suite in suites:
        app = suite.get("app") or {}
        if suite.get("latest_check_runs_count") or suite.get("id") in replaced:
            continue
        run = _run(suite, str(app.get("name") or "CI"))
        # Apps that may write checks get a suite on every push, and most never touch it: only
        # Actions' own says something is coming, and its workflow runs say it better.
        awaited = workflows is None and app.get("slug") == "github-actions"
        if run.state == "failed" or (run.state == "pending" and awaited):
            extra.append(run)
    return extra


def _workflows_to_report(workflows: list[Any], any_failed: bool) -> list[Check]:
    """Workflow runs that say what no check run does: still to run, or failed to start."""
    replaced = _replaced(workflows)
    report: list[Check] = []
    for item in workflows:
        if item in replaced:
            continue
        run = _run(item, f"workflow {item.get('name') or 'unnamed'}")
        if run.state == "pending" or (run.state == "failed" and not any_failed):
            report.append(run)
    return report


async def commit_checks(access: GithubAccess, repo: str, sha: str) -> CommitChecks:
    commit = f"/repos/{repo}/commits/{sha}"
    runs, all_runs = await _all(access, f"{commit}/check-runs", "check_runs")
    read = await _statuses(access, commit)
    statuses, all_statuses = read or ([], True)
    suites, all_suites = await _all(access, f"{commit}/check-suites", "check_suites")
    workflows = await _workflow_runs(access, repo, sha)

    checks = [_run(item, str(item.get("name") or "unnamed"), item.get("id")) for item in runs]
    checks += [_status(item) for item in statuses]
    any_failed = any(check.state == "failed" for check in checks)
    extra = _without_check_runs(suites, workflows)
    extra += _workflows_to_report(workflows or [], any_failed)
    seen = {check.name for check in checks}
    checks += [check for check in extra if check.name not in seen]
    complete = all_runs and all_statuses and all_suites
    return CommitChecks(tuple(checks), complete, statuses_read=read is not None)
