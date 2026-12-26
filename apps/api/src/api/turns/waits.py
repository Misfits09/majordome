"""Durable waits of a turn: registering one, and waking the session once when it ends.

A wait ends through whichever comes first: this process's timer or poll, a webhook
(``services/github_events.py``), or the sweeper, which covers a server that stopped
(``bootstrap/background.py``). Each of them must claim the stored wait before it wakes the
session, so the session is woken once, and never for a wait a person cancelled.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
import uuid
from collections.abc import Awaitable, Callable, Coroutine
from dataclasses import dataclass
from typing import Any

from agent_core.subagent_report import render_for_parent
from agent_core.subagents import result_from_dict

from api.services.git_credentials import GitCredentialBundle
from api.services.github_read_access import github_read_access
from api.services.github_watches import pushed_head
from api.services.subagent_runs import get_subagent_run_store
from api.services.waits import SessionWait, get_wait_store, settle_waits
from api.turns.context import TurnContext
from api.turns.shared import _background_tasks
from specifications.interfaces.agent import SUBAGENT_RUN_ACTIVE, WaitOutcome
from specifications.interfaces.events import EventType, SessionEvent
from specifications.interfaces.git_host import ForgeError

logger = logging.getLogger(__name__)

PROCESS_POLL_SECONDS = 2.0
SUBAGENT_POLL_SECONDS = 3.0
# Webhooks report CI and reviews at once; the poll covers a deployment that receives none.
FORGE_POLL_SECONDS = 300.0
FORGE_TARGETS = ("ci_status", "review")


@dataclass(frozen=True)
class _Ended:
    """How a wait ended, in the words of its card and of the turn that follows."""

    status: str
    summary: str
    prompt: str


@dataclass(frozen=True)
class _Target:
    """What a wait is on. ``forge``, ``repo`` and ``number`` are for CI and reviews."""

    kind: str
    identifier: str
    seconds: int
    forge: str = "github"
    repo: str = ""
    number: int | None = None
    sha: str = ""


# -- waking ----------------------------------------------------------------------------------


async def _wake(ctx: TurnContext, wait_id: str, target: _Target, ended: _Ended) -> None:
    """Wake the session for a wait that ended, unless something else already did."""
    org, store = ctx.session.tenant_org_id, get_wait_store(ctx.req.db_mgr)
    if not await store.claim_wait(ctx.session_id, wait_id, org):
        return
    await ctx.req.event_bus.publish(
        SessionEvent(
            session_id=ctx.session_id,
            event_type=EventType.WAIT_COMPLETED,
            payload={
                "wait_id": wait_id,
                "wait_type": target.kind,
                "target": target.identifier,
                "status": ended.status,
                "summary": ended.summary,
            },
        )
    )
    from api.turns.tasks import spawn_follow_up

    # The wait is settled with the turn's record: a crash in between leaves both or neither, and
    # a person who stops the session meanwhile cancelled the wait, so nothing starts.
    await spawn_follow_up(ctx.req, ended.prompt, model=ctx.effective_model, ends_waits=(wait_id,))


def _arm(
    ctx: TurnContext, wait_id: str, target: _Target, until: Coroutine[Any, Any, _Ended | None]
) -> None:
    """Run ``until`` in the background and wake the session with what it returns."""

    async def run() -> None:
        ended = await until
        if ended is not None:
            await _wake(ctx, wait_id, target, ended)

    task = asyncio.create_task(run())
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)


async def _timer(target: _Target) -> _Ended:
    await asyncio.sleep(target.seconds)
    summary = f"Timer delay of {target.identifier}s expired."
    return _Ended("completed", summary, f"{summary} Resuming execution.")


async def _process_exit(ctx: TurnContext, target: _Target) -> _Ended | None:
    from agent_core.tools.processes import get_process, is_valid_id

    driver, process = ctx.req.driver, target.identifier
    if driver is None or not is_valid_id(process):
        logger.warning("Nothing to watch for process %s of %s", process, ctx.session_id)
        return None
    deadline = time.monotonic() + target.seconds
    while time.monotonic() < deadline:
        await asyncio.sleep(PROCESS_POLL_SECONDS)
        try:
            info = await get_process(driver, ctx.session_id, process)
        except Exception as err:
            logger.warning("Error inspecting process %s: %s", process, err)
            break
        if info is not None and not info.running:
            return _Ended(
                "completed",
                f"Background process {process} completed.",
                f"Background process {process} completed. Resuming execution.",
            )
    return _Ended(
        "timeout",
        f"Wait timeout of {target.seconds}s expired for process {process}.",
        f"Background process {process} timed out after {target.seconds}s. Resuming execution.",
    )


async def _subagent_report(ctx: TurnContext, target: _Target) -> _Ended:
    """The child's rendered report once its run ends."""
    store, child = get_subagent_run_store(ctx.req.db_mgr), target.identifier
    deadline = time.monotonic() + target.seconds
    while time.monotonic() < deadline:
        await asyncio.sleep(SUBAGENT_POLL_SECONDS)
        try:
            run = await store.get_run(ctx.session.tenant_org_id, ctx.session_id, child)
        except Exception:
            logger.warning("Could not read subagent run %s", child, exc_info=True)
            continue
        if run is not None and run.status in SUBAGENT_RUN_ACTIVE:
            continue
        if run is None:
            report = f"There is no subagent {child} in this session."
        elif run.result is None:
            report = f"Subagent {child} ended ({run.status}) without a result."
        else:
            report = render_for_parent(result_from_dict(run.result))
        summary = f"Subagent {child} finished."
        return _Ended("completed", summary, f"{summary} Resuming execution.\n\n{report}")
    summary = f"Subagent {child} is still running after {target.seconds}s."
    return _Ended("timeout", summary, f"{summary} Resuming execution.")


async def _forge_result(
    ctx: TurnContext, wait_id: str, target: _Target, git_bundle: GitCredentialBundle | None
) -> _Ended | None:
    """CI or a review, read now and then. The session keeps following the pull request
    afterwards: only the wait is over."""
    store, org = get_wait_store(ctx.req.db_mgr), ctx.session.tenant_org_id
    deadline = time.monotonic() + target.seconds
    while (left := deadline - time.monotonic()) > 0:
        await asyncio.sleep(min(FORGE_POLL_SECONDS, left))
        wait = await store.get_wait(ctx.session_id, wait_id, org)
        if wait is None or wait.status != "waiting":
            return None
        locks = ctx.req.session_locks
        if target.number is None or (locks is not None and locks.is_locked(ctx.session_id)):
            continue
        status, summary, settled = await _read_state(ctx, git_bundle, target)
        if settled:
            return _Ended(
                status,
                summary,
                f"{target.kind} update for {target.identifier}: {summary} "
                "Proceed with the next steps.",
            )
    summary = f"Wait timeout of {target.seconds}s expired for {target.kind} on {target.identifier}."
    return _Ended("timeout", summary, f"{summary} Resuming execution to verify status directly.")


async def _read_state(
    ctx: TurnContext, git_bundle: GitCredentialBundle | None, target: _Target
) -> tuple[str, str, bool]:
    assert target.number is not None
    if target.kind == "review":
        if target.forge != "github":
            return "pending", "", False  # reported by its webhook
        return await _check_github_review_poll(ctx, git_bundle, target.repo, target.number)
    if target.forge != "github":
        return await _check_forge_ci(ctx, git_bundle, target)
    return await _check_github_ci_poll(ctx, git_bundle, target.repo, target.number, target.sha)


# -- what CI and reviewers say ---------------------------------------------------------------


# Right after a push GitHub takes a few seconds to create a commit's checks.
NO_CHECKS_GRACE_SECONDS = 15.0
NO_CHECKS_ATTEMPTS = 4


async def _ci_already_settled(
    ctx: TurnContext, git_bundle: GitCredentialBundle | None, target: _Target
) -> str | None:
    """What to tell the agent instead of waiting, when CI has already finished or never runs.

    A wait on finished CI only woke the session at its timeout (30 minutes and more), and a
    wait on a pull request with no CI at all could never end any other way. Right after a push
    the pull request still points at its previous head for a few seconds: that commit's result is
    never reported, the wait is registered for the new one instead.
    """
    status = ""
    summary = ""
    for attempt in range(NO_CHECKS_ATTEMPTS):
        status, summary, settled = await _read_state(ctx, git_bundle, target)
        if settled:
            return f"{summary} No wait was registered: act on this result now."
        if status not in ("none", "stale"):
            return None
        if attempt < NO_CHECKS_ATTEMPTS - 1:
            await asyncio.sleep(NO_CHECKS_GRACE_SECONDS)
    if status == "stale":
        return None
    tool = "github_pull_request" if target.forge == "github" else "forge_change_request"
    return (
        f"{summary} No wait was registered: read the pull request's state "
        f"(`{tool}`) and decide what to do instead of waiting for CI."
    )


async def _expected_head(ctx: TurnContext, repo: str, branch: str, sha: str | None) -> str:
    """The commit a CI wait is about: the one named, else the one the session last pushed.

    Read from the stored session, not the turn's snapshot: the push happened during this turn.
    """
    if sha:
        return sha
    record = await ctx.req.store.get_session(ctx.session_id)
    return pushed_head(record.metadata if record is not None else None, repo, branch)


def _is_other_commit(head_sha: str, expected: str) -> bool:
    return bool(expected) and not (head_sha.startswith(expected) or expected.startswith(head_sha))


async def _check_forge_ci(
    ctx: TurnContext, git_bundle: GitCredentialBundle | None, target: _Target
) -> tuple[str, str, bool]:
    """(status, summary, settled) of CI on GitLab or Bitbucket, like ``_check_github_ci_poll``."""
    engine, token = ctx.req.git_engine, (git_bundle.forge_tokens if git_bundle else {})
    if engine is None or target.number is None or target.forge not in token:
        return "", "", False
    forge, secret, name = engine.forges[target.forge], token[target.forge], target.identifier
    try:
        change = await forge.change(target.repo, target.number, secret)
        expected = await _expected_head(ctx, target.repo, change.source_branch, target.sha)
        if _is_other_commit(change.head_sha, expected):
            return "stale", f"{name} still points at {change.head_sha[:8]}", False
        jobs = await forge.jobs(target.repo, change.head_sha, secret)
    except ForgeError as err:
        logger.warning("Could not read the CI of %s: %s", name, err)
        return "", "", False
    if failed := [job.name for job in jobs if job.state == "failure"]:
        return "failed", f"CI failed on {name} ({', '.join(failed[:5])})", True
    if any(job.state == "pending" for job in jobs):
        return "in_progress", "", False
    if not jobs:
        return "none", f"No CI ran on {name} (head {change.head_sha[:8]}).", False
    return "completed", f"All {len(jobs)} CI job(s) passed on {name}.", True


async def _check_github_ci_poll(
    ctx: TurnContext,
    git_bundle: GitCredentialBundle | None,
    repo: str,
    pr_num: int,
    expected_sha: str = "",
) -> tuple[str, str, bool]:
    """(status, summary, settled) of CI on the commit the session waits for.

    ``stale`` when the pull request does not point at that commit yet (GitHub moves its head a
    few seconds after a push); the checks read are always those of the expected commit.
    """
    if git_bundle is None:
        return "", "", False
    access = await github_read_access(
        ctx.req.git_engine, ctx.req.db_mgr, ctx.session.tenant_org_id, git_bundle, repo
    )
    if not access or not access.token:
        return "", "", False
    try:
        from agent_core.tools.github_client import request as gh_request

        pull = await gh_request(access, "GET", f"/repos/{repo}/pulls/{pr_num}")
        head = pull.get("head") or {}
        head_sha = str(head.get("sha") or "")
        if not head_sha:
            return "", "", False
        expected = await _expected_head(ctx, repo, str(head.get("ref") or ""), expected_sha)
        if _is_other_commit(head_sha, expected):
            return (
                "stale",
                f"{repo}#{pr_num} still points at {head_sha[:8]}, not {expected[:8]}",
                False,
            )
        runs_data = await gh_request(
            access, "GET", f"/repos/{repo}/commits/{head_sha}/check-runs", params={"per_page": 100}
        )
        check_runs = runs_data.get("check_runs", [])
        status_data = await gh_request(access, "GET", f"/repos/{repo}/commits/{head_sha}/status")
        statuses = status_data.get("statuses", [])

        failed = [
            r.get("name") or "unnamed"
            for r in check_runs
            if r.get("conclusion") in ("failure", "timed_out", "cancelled", "action_required")
        ] + [
            s.get("context") or "unnamed"
            for s in statuses
            if s.get("state") in ("failure", "error")
        ]
        if failed:
            return "failed", f"CI failed on {repo}#{pr_num} ({', '.join(failed[:5])})", True

        in_progress = any(
            r.get("status") in ("in_progress", "queued", "pending") for r in check_runs
        ) or any(s.get("state") == "pending" for s in statuses)

        total = len(check_runs) + len(statuses)
        if total > 0 and not in_progress:
            return "completed", f"All {total} CI check(s) passed on {repo}#{pr_num}.", True
        if total == 0:
            behind = pull.get("mergeable_state") == "behind"
            return (
                "none",
                f"No CI check or status is reported on {repo}#{pr_num} (head {head_sha[:8]})"
                + (
                    ": the branch is behind its base, and this repository's CI may only run on "
                    "an up-to-date branch."
                    if behind
                    else ": CI may not run for this repository, branch or set of paths."
                ),
                False,
            )

        return "in_progress", "", False
    except Exception as exc:
        logger.warning("Error checking GitHub CI poll for %s#%s: %s", repo, pr_num, exc)
        return "", "", False


async def _check_github_review_poll(
    ctx: TurnContext,
    git_bundle: GitCredentialBundle | None,
    repo: str,
    pr_num: int,
) -> tuple[str, str, bool]:
    if git_bundle is None:
        return "", "", False
    access = await github_read_access(
        ctx.req.git_engine, ctx.req.db_mgr, ctx.session.tenant_org_id, git_bundle, repo
    )
    if not access or not access.token:
        return "", "", False
    try:
        from agent_core.tools.github_client import request as gh_request

        reviews = await gh_request(access, "GET", f"/repos/{repo}/pulls/{pr_num}/reviews")
        substantive = [r for r in reviews if r.get("state") in ("APPROVED", "CHANGES_REQUESTED")]
        if substantive:
            latest = substantive[-1]
            state = str(latest.get("state") or "")
            author = (latest.get("user") or {}).get("login") or "reviewer"
            return state, f"PR review submitted by {author}: {state}.", True
        return "pending", "", False
    except Exception as exc:
        logger.warning("Error checking GitHub review poll for %s#%s: %s", repo, pr_num, exc)
        return "", "", False


# -- registering a wait -----------------------------------------------------------------------

_CHANGE_URL = re.compile(
    r"^https?://[^/]+/(?P<repo>.+?)/(?:pull|pull-requests|-/merge_requests)/(?P<number>\d+)", re.I
)
_CHANGE_REF = re.compile(r"^(?P<repo>[^#!\s]+/[^#!\s]+)[#!](?P<number>\d+)$")
_NUMBER = re.compile(r"^[#!]?(\d+)$")


def _parse_repo_pr(identifier: str, default_repo: str = "") -> tuple[str, int | None]:
    """The repository and number in a pull or merge request's URL or short form."""
    clean = identifier.strip()
    if found := _CHANGE_URL.match(clean) or _CHANGE_REF.match(clean):
        return found["repo"].lower(), int(found["number"])
    if found := _NUMBER.match(clean):
        return default_repo.lower(), int(found[1])
    return clean.lower(), None


def _forge_kind(ctx: TurnContext | None, identifier: str, repo: str) -> str:
    """Which forge the pull request is on: named by its address or GitLab's ``!``, else the one
    of the session's own repository when that is the one meant."""
    engine = ctx.req.git_engine if ctx is not None else None
    if engine is None:
        return "github"
    if "://" in identifier:
        forge = engine.forge_of(identifier)
        return forge.kind if forge is not None else "github"
    if "!" in identifier:
        return "gitlab"
    own = str(ctx.session.git_repo or "") if ctx is not None else ""
    forge = engine.forge_of(own) if own else None
    return (
        forge.kind if forge is not None and forge.repository_of(own).lower() == repo else "github"
    )


def _target_of(
    ctx: TurnContext | None, kind: str, identifier: str, timeout: int | None, sha: str | None
) -> _Target:
    """The wait asked for, its identifier in one form and its time bounded by its kind."""
    if kind in FORGE_TARGETS:
        known = (ctx.session.metadata or {}) if ctx is not None else {}
        repo, number = _parse_repo_pr(
            identifier, default_repo=str(known.get("github_repo") or known.get("git_repo") or "")
        )
        return _Target(
            kind,
            f"{repo}#{number}" if number is not None else repo,
            max(30, min(timeout or 1800, 7200)),
            forge=_forge_kind(ctx, identifier.strip(), repo),
            repo=repo,
            number=number,
            sha=sha or "",
        )
    if kind == "time":
        asked = float(identifier) if identifier.replace(".", "", 1).isdigit() else 30.0
        delay = max(1.0, min(asked, 86400.0))
        return _Target(kind, str(delay), int(delay))
    return _Target(kind, identifier.strip(), max(5, min(timeout or 600, 3600)))


async def _persist(ctx: TurnContext, wait_id: str, target: _Target) -> None:
    """Store the wait, replacing an earlier one on the same target: a second ``wait_for`` on a
    pull request must not wake the session twice."""
    waits, org = get_wait_store(ctx.req.db_mgr), ctx.session.tenant_org_id
    await settle_waits(
        waits, ctx.session_id, org, status="cancelled", kind=target.kind, target=target.identifier
    )
    await waits.create_wait(
        SessionWait(
            id=wait_id,
            session_id=ctx.session_id,
            tenant_org_id=org,
            kind=target.kind,
            target=target.identifier,
            deadline=int(time.time()) + target.seconds,
            metadata={
                "requester": ctx.req.author_user_id or "",
                **({"sha": target.sha} if target.sha else {}),
            },
        )
    )


def _start_watching(
    ctx: TurnContext, wait_id: str, target: _Target, git_bundle: GitCredentialBundle | None
) -> None:
    if target.kind in FORGE_TARGETS:
        _arm(ctx, wait_id, target, _forge_result(ctx, wait_id, target, git_bundle))
    elif target.kind == "time":
        _arm(ctx, wait_id, target, _timer(target))
    elif target.kind == "subagent":
        _arm(ctx, wait_id, target, _subagent_report(ctx, target))
    elif target.kind == "process_exit":
        _arm(ctx, wait_id, target, _process_exit(ctx, target))


_ARMED = {
    "time": "Waiting for timer delay of {identifier}s. Turn paused; will wake after delay.",
    "subagent": (
        "Waiting for subagent {identifier} (timeout: {seconds}s). Turn paused; it wakes with the "
        "subagent's report."
    ),
    "process_exit": (
        "Waiting for background process {identifier} to exit. Turn paused; will wake when "
        "process completes."
    ),
}
_ARMED_FORGE = (
    "Waiting for {kind} on {identifier} (timeout: {seconds}s). Turn paused; will automatically "
    "wake upon webhook arrival or timeout."
)


def build_wait_for(
    session_id: str,
    event_bus: Any,
    github_watch: Any,
    ctx: TurnContext | None = None,
    git_bundle: GitCredentialBundle | None = None,
) -> Callable[[str, str, int | None, str | None], Awaitable[WaitOutcome]]:
    """The ``wait_for`` tool's callback, bound to one turn."""

    async def wait_for(
        kind: str, identifier: str, timeout_seconds: int | None, sha: str | None = None
    ) -> WaitOutcome:
        wait_id = f"wait_{uuid.uuid4().hex[:12]}"
        target = _target_of(ctx, kind, identifier, timeout_seconds, sha)
        if kind == "ci_status" and target.number is not None and ctx is not None:
            if settled := await _ci_already_settled(ctx, git_bundle, target):
                return WaitOutcome(settled, registered=False)
        if ctx is not None:
            try:
                await _persist(ctx, wait_id, target)
            except Exception:
                logger.exception("Could not store a wait of session %s", session_id)
                return WaitOutcome(
                    "The wait could not be saved, so nothing would wake you: check the state "
                    "yourself instead of waiting.",
                    registered=False,
                )
        reason = f"{kind} on {target.identifier}"
        payload: dict[str, Any] = {
            "wait_id": wait_id,
            "wait_type": kind,
            "target": target.identifier,
            "timeout_seconds": target.seconds,
            "reason": reason,
        }
        if sha:
            payload["sha"] = sha
        await event_bus.publish(
            SessionEvent(session_id=session_id, event_type=EventType.WAIT_STARTED, payload=payload)
        )
        if target.kind in FORGE_TARGETS:
            branch = ctx.session.git_branch if ctx is not None and target.number is None else None
            await github_watch(target.repo, target.number, branch=branch, wake=True)
        if ctx is not None:
            ctx.state.is_waiting = True
            ctx.state.wait_target = reason
            ctx.state.wait_summary = f"Waiting for {reason}. Durable wait registered; turn paused."
            _start_watching(ctx, wait_id, target, git_bundle)
        text = _ARMED.get(kind, _ARMED_FORGE).format(
            kind=kind, identifier=target.identifier, seconds=target.seconds
        )
        return WaitOutcome(text, registered=True)

    return wait_for
