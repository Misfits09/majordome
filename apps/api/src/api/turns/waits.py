"""Durable waits of a turn: registering one, and waking the session once when it ends.

A wait ends through whichever comes first: this process's timer or poll, a webhook
(``services/github_events.py``), or the sweeper (``bootstrap/background.py``), which wakes the
overdue ones and, when the process watching a wait stopped, takes the watch over from the stored
row. Each of them must claim the stored wait before it wakes the session, so the session is woken
once, and never for a wait a person cancelled.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
import uuid
from collections.abc import Awaitable, Callable, Coroutine
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from agent_core.subagent_report import render_for_parent
from agent_core.subagents import result_from_dict
from agent_core.tools.github_checks import commit_checks
from fastapi import FastAPI

from api.db.session import DatabaseSessionManager, current_tenant_org_id
from api.services import waits as waits_service
from api.services.ci_state import CiVerdict, forge_verdict, github_verdict
from api.services.git_credentials import GitCredentialBundle, resolve_session_git_credentials
from api.services.github_read_access import github_read_access
from api.services.github_watches import GithubWatchStore, is_other_commit, pushed_head
from api.services.metrics import session_locks_of
from api.services.queued_messages import turn_running
from api.services.settings import effective_settings
from api.services.subagent_runs import get_subagent_run_store
from api.services.waits import SessionWait, claim_unwatched_waits, get_wait_store, settle_waits
from api.turns.context import TurnContext, TurnRequest
from api.turns.limits import last_limits
from api.turns.shared import _background_tasks
from specifications.interfaces.agent import SUBAGENT_RUN_ACTIVE, WaitOutcome
from specifications.interfaces.events import EventType, SessionEvent
from specifications.interfaces.git_host import ForgeError
from specifications.interfaces.session import SessionRecord

logger = logging.getLogger(__name__)

PROCESS_POLL_SECONDS = 2.0
# A minute of polls that read nothing: the agent is told the state is unknown.
PROCESS_UNREADABLE_POLLS = 30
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
    # When the wait began: a review given before it is not what is waited for.
    since: int = 0


@dataclass(frozen=True)
class _Adopted:
    """What watching a wait needs, rebuilt from its stored row: the turn that asked is gone."""

    session_id: str
    session: SessionRecord
    req: TurnRequest


_Watching = TurnContext | _Adopted
# Starts the turn that follows a wait, given its prompt and the wait it settles.
_FollowUp = Callable[[str, str], Awaitable[object]]


# -- waking ----------------------------------------------------------------------------------


async def _wake(
    ctx: _Watching, wait_id: str, target: _Target, ended: _Ended, follow_up: _FollowUp
) -> None:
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
    # The wait is settled with the turn's record: a crash in between leaves both or neither, and
    # a person who stops the session meanwhile cancelled the wait, so nothing starts.
    await follow_up(ended.prompt, wait_id)


async def _while_watched(
    ctx: _Watching, wait_id: str, until: Coroutine[Any, Any, _Ended | None]
) -> _Ended | None:
    """What ``until`` returns, renewing the watch meanwhile; None once the wait is closed."""
    store, org = get_wait_store(ctx.req.db_mgr), ctx.session.tenant_org_id
    watching = asyncio.create_task(until)
    try:
        while True:
            done, _ = await asyncio.wait({watching}, timeout=waits_service.WATCH_BEAT_SECONDS)
            if done:
                return watching.result()
            lease = int(time.time()) + waits_service.WATCH_LEASE_SECONDS
            try:
                if not await store.watch_wait(ctx.session_id, wait_id, org, lease):
                    return None
            except Exception as err:
                logger.warning("Could not renew the watch of wait %s: %s", wait_id, err)
    finally:
        watching.cancel()


def _arm(
    ctx: _Watching,
    wait_id: str,
    target: _Target,
    until: Coroutine[Any, Any, _Ended | None],
    follow_up: _FollowUp,
) -> None:
    """Run ``until`` in the background and wake the session with what it returns."""

    async def run() -> None:
        ended = await _while_watched(ctx, wait_id, until)
        if ended is not None:
            await _wake(ctx, wait_id, target, ended, follow_up)

    task = asyncio.create_task(run())
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)


async def _timer(target: _Target) -> _Ended:
    await asyncio.sleep(target.seconds)
    summary = f"Timer delay of {target.identifier}s expired."
    return _Ended("completed", summary, f"{summary} Resuming execution.")


async def _process_exit(ctx: _Watching, target: _Target) -> _Ended | None:
    from agent_core.tools.processes import get_process, is_valid_id

    driver, process = ctx.req.driver, target.identifier
    if driver is None or not is_valid_id(process):
        logger.warning("Nothing to watch for process %s of %s", process, ctx.session_id)
        return None
    deadline = time.monotonic() + target.seconds
    unreadable = 0
    while time.monotonic() < deadline:
        await asyncio.sleep(PROCESS_POLL_SECONDS)
        try:
            info = await get_process(driver, ctx.session_id, process)
        except Exception as err:
            logger.warning("Error inspecting process %s: %s", process, err)
            info = None
        if info is not None and not info.running:
            return _Ended(
                "completed",
                f"Background process {process} completed.",
                f"Background process {process} completed. Resuming execution.",
            )
        unreadable = unreadable + 1 if info is None else 0
        if unreadable >= PROCESS_UNREADABLE_POLLS:
            break
    if unreadable:
        summary = f"The state of background process {process} could not be read."
        return _Ended(
            "failed",
            summary,
            f"{summary} It may still be running: check it before doing anything about it.",
        )
    return _Ended(
        "timeout",
        f"Wait timeout of {target.seconds}s expired for process {process}.",
        f"Background process {process} timed out after {target.seconds}s. Resuming execution.",
    )


async def _subagent_report(ctx: _Watching, target: _Target) -> _Ended:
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
    ctx: _Watching,
    wait_id: str,
    target: _Target,
    git_bundle: GitCredentialBundle | None,
    first_after: float | None = None,
) -> _Ended | None:
    """CI or a review, read now and then. The session keeps following the pull request
    afterwards: only the wait is over."""
    store, org = get_wait_store(ctx.req.db_mgr), ctx.session.tenant_org_id
    deadline = time.monotonic() + target.seconds
    pause = FORGE_POLL_SECONDS if first_after is None else first_after
    while (left := deadline - time.monotonic()) > 0:
        await asyncio.sleep(min(pause, left))
        pause = FORGE_POLL_SECONDS
        wait = await store.get_wait(ctx.session_id, wait_id, org)
        if wait is None or wait.status != "waiting":
            return None
        if target.number is None or await _is_busy(ctx):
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


async def _is_busy(ctx: _Watching) -> bool:
    """Whether a turn of the session runs, on this replica or another."""
    locks = ctx.req.session_locks
    if locks is not None and locks.is_locked(ctx.session_id):
        return True
    return await turn_running(
        ctx.req.store,
        ctx.req.orchestrator,
        ctx.req.db_mgr,
        ctx.session.tenant_org_id,
        ctx.session_id,
    )


async def _told(ctx: _Watching, repo: str, number: int, sha: str, verdict: CiVerdict) -> None:
    """Note that the session has this result, so that its webhooks do not wake it again."""
    await GithubWatchStore(ctx.req.db_mgr).note_ci(
        ctx.session.tenant_org_id,
        ctx.session_id,
        repo,
        number,
        sha,
        failed=verdict.state == "failed",
    )


async def _read_state(
    ctx: _Watching, git_bundle: GitCredentialBundle | None, target: _Target
) -> tuple[str, str, bool]:
    assert target.number is not None
    if target.kind == "review":
        if target.forge != "github":
            return "pending", "", False  # reported by its webhook
        return await _check_github_review_poll(
            ctx, git_bundle, target.repo, target.number, target.since
        )
    if target.forge != "github":
        return await _check_forge_ci(ctx, git_bundle, target)
    return await _check_github_ci_poll(ctx, git_bundle, target.repo, target.number, target.sha)


# -- what CI and reviewers say ---------------------------------------------------------------


# Right after a push GitHub takes a few seconds to create a commit's checks.
NO_CHECKS_GRACE_SECONDS = 15.0
NO_CHECKS_ATTEMPTS = 4


async def _ci_already_settled(
    ctx: _Watching, git_bundle: GitCredentialBundle | None, target: _Target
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


async def _expected_head(ctx: _Watching, repo: str, branch: str, sha: str | None) -> str:
    """The commit a CI wait is about: the one named, else the one the session last pushed.

    Read from the stored session, not the turn's snapshot: the push happened during this turn.
    """
    if sha:
        return sha
    record = await ctx.req.store.get_session(ctx.session_id, include_history=False)
    return pushed_head(record.metadata if record is not None else None, repo, branch)


async def _check_forge_ci(
    ctx: _Watching, git_bundle: GitCredentialBundle | None, target: _Target
) -> tuple[str, str, bool]:
    """(status, summary, settled) of CI on GitLab or Bitbucket, like ``_check_github_ci_poll``."""
    engine, token = ctx.req.git_engine, (git_bundle.forge_tokens if git_bundle else {})
    if engine is None or target.number is None or target.forge not in token:
        return "", "", False
    forge, secret, name = engine.forges[target.forge], token[target.forge], target.identifier
    try:
        change = await forge.change(target.repo, target.number, secret)
        expected = await _expected_head(ctx, target.repo, change.source_branch, target.sha)
        if is_other_commit(change.head_sha, expected):
            return "stale", f"{name} still points at {change.head_sha[:8]}", False
        verdict = forge_verdict(await forge.jobs(target.repo, change.head_sha, secret))
    except ForgeError as err:
        logger.warning("Could not read the CI of %s: %s", name, err)
        return "", "", False
    if verdict.settled:
        await _told(ctx, target.repo, target.number, change.head_sha, verdict)
    if verdict.state == "failed":
        return "failed", f"CI failed on {name} ({', '.join(verdict.failed[:5])})", True
    if verdict.state == "pending":
        return "in_progress", "", False
    if verdict.state == "none":
        return "none", f"No CI ran on {name} (head {change.head_sha[:8]}).", False
    return "completed", f"All {verdict.total} CI job(s) passed on {name}.", True


async def _check_github_ci_poll(
    ctx: _Watching,
    git_bundle: GitCredentialBundle | None,
    repo: str,
    pr_num: int,
    expected_sha: str = "",
    *,
    current_head: bool = False,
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
        expected = ""
        if not current_head:
            expected = await _expected_head(ctx, repo, str(head.get("ref") or ""), expected_sha)
        if is_other_commit(head_sha, expected):
            return (
                "stale",
                f"{repo}#{pr_num} still points at {head_sha[:8]}, not {expected[:8]}",
                False,
            )
        verdict = github_verdict(await commit_checks(access, repo, head_sha))
        # A card that only shows where CI stands tells the agent nothing: a wake is still due.
        if verdict.settled and not current_head:
            await _told(ctx, repo, pr_num, head_sha, verdict)
        if verdict.state == "failed":
            failed = ", ".join(verdict.failed[:5])
            return "failed", f"CI failed on {repo}#{pr_num} ({failed})", True
        if verdict.state == "passed":
            passed = f"All {verdict.total} CI check(s) passed on {repo}#{pr_num}."
            return "completed", passed + verdict.note, True
        if verdict.state == "none":
            behind = pull.get("mergeable_state") == "behind"
            return (
                "none",
                f"No CI check or status is reported on {repo}#{pr_num} (head {head_sha[:8]})"
                + (
                    ": the branch is behind its base, and this repository's CI may only run on "
                    "an up-to-date branch."
                    if behind
                    else ": CI may not run for this repository, branch or set of paths."
                )
                + verdict.note,
                False,
            )

        return "in_progress", "", False
    except Exception as exc:
        logger.warning("Error checking GitHub CI poll for %s#%s: %s", repo, pr_num, exc)
        return "", "", False


# How far GitHub's clock may be behind the platform's.
_CLOCK_SKEW_SECONDS = 30
_REVIEW_PAGES = 30


def _submitted_at(review: dict[str, Any]) -> float:
    try:
        return datetime.fromisoformat(str(review.get("submitted_at"))).timestamp()
    except ValueError:
        return 0.0


def _answering_review(
    reviews: list[dict[str, Any]], since: int, head_sha: str
) -> dict[str, Any] | None:
    """The newest verdict given since the wait began, one on the current head first."""
    new = [
        review
        for review in reviews
        if review.get("state") in ("APPROVED", "CHANGES_REQUESTED")
        and _submitted_at(review) >= since - _CLOCK_SKEW_SECONDS
    ]
    on_head = [review for review in new if review.get("commit_id") == head_sha]
    found = on_head or new
    return found[-1] if found else None


async def _check_github_review_poll(
    ctx: _Watching,
    git_bundle: GitCredentialBundle | None,
    repo: str,
    pr_num: int,
    since: int = 0,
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

        path = f"/repos/{repo}/pulls/{pr_num}"
        reviews: list[dict[str, Any]] = []
        for page in range(1, _REVIEW_PAGES + 1):
            batch = await gh_request(
                access, "GET", f"{path}/reviews", params={"per_page": 100, "page": page}
            )
            reviews.extend(batch or [])
            if len(batch or []) < 100:
                break
        pull = await gh_request(access, "GET", path)
        head_sha = str((pull.get("head") or {}).get("sha") or "")
        if latest := _answering_review(reviews, since, head_sha):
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


def _forge_kind(ctx: _Watching | None, identifier: str, repo: str) -> str:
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
            since=int(time.time()),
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
                **({"since": target.since} if target.since else {}),
                **({"forge": target.forge} if target.kind in FORGE_TARGETS else {}),
            },
            watched_until=int(time.time()) + waits_service.WATCH_LEASE_SECONDS,
        )
    )


def _start_watching(
    ctx: _Watching,
    wait_id: str,
    target: _Target,
    git_bundle: GitCredentialBundle | None,
    follow_up: _FollowUp,
    *,
    first_forge_poll: float | None = None,
) -> None:
    if target.kind in FORGE_TARGETS:
        until = _forge_result(ctx, wait_id, target, git_bundle, first_forge_poll)
    elif target.kind == "time":
        until = _timer(target)
    elif target.kind == "subagent":
        until = _subagent_report(ctx, target)
    elif target.kind == "process_exit":
        until = _process_exit(ctx, target)
    else:
        return
    _arm(ctx, wait_id, target, until, follow_up)


def _follow_up_of(ctx: TurnContext) -> _FollowUp:
    """A turn that carries on from ``ctx``'s: same services, same requester, same limits."""

    async def follow_up(prompt: str, wait_id: str) -> None:
        from api.turns.tasks import spawn_follow_up

        await spawn_follow_up(ctx.req, prompt, model=ctx.effective_model, ends_waits=(wait_id,))

    return follow_up


# -- taking over the watch of a process that stopped ------------------------------------------

# A timer needs nobody to watch it: the sweeper ends it at its deadline.
WATCHED_KINDS = ("process_exit", "subagent", *FORGE_TARGETS)


async def adopt_unwatched_waits(app: FastAPI, admin_db: DatabaseSessionManager | None) -> None:
    """Watch, from their stored rows, the waits whose watcher stopped (a restart, a dead pod)."""
    store = getattr(app.state, "wait_store", None)
    if store is None:
        return
    for wait in await claim_unwatched_waits(admin_db, store, WATCHED_KINDS):
        token = current_tenant_org_id.set(wait.tenant_org_id)
        try:
            await _adopt(app, wait)
        except Exception:
            logger.exception("Could not take over wait %s of %s", wait.id, wait.session_id)
        finally:
            current_tenant_org_id.reset(token)


async def _adopt(app: FastAPI, wait: SessionWait) -> None:
    state, org = app.state, wait.tenant_org_id
    record = await state.session_store.get_session(wait.session_id, org, include_history=False)
    if record is None:
        return
    requester = str(wait.metadata.get("requester") or "") or None
    ctx = _adopted(app, record, requester)
    target = _stored_target(ctx, wait)
    git_bundle = await _adopted_git(ctx, target) if target.kind in FORGE_TARGETS else None

    async def follow_up(prompt: str, wait_id: str) -> None:
        from api.turns.tasks import start_turn_on_session

        await start_turn_on_session(
            app,
            org,
            wait.session_id,
            prompt,
            synthetic_prompt=True,
            author_user_id=requester,
            ends_waits=(wait_id,),
        )

    # What CI or a reviewer said while nobody watched is read at once.
    _start_watching(ctx, wait.id, target, git_bundle, follow_up, first_forge_poll=0)


def _adopted(app: FastAPI, record: SessionRecord, requester: str | None) -> _Adopted:
    state = app.state
    return _Adopted(
        record.session_id,
        record,
        TurnRequest(
            session_id=record.session_id,
            prompt="",
            orchestrator=state.orchestrator,
            event_bus=state.event_bus,
            driver=getattr(state, "sandbox_driver", None),
            registry=getattr(state, "tool_registry", None),
            store=state.session_store,
            git_engine=getattr(state, "git_engine", None),
            db_mgr=getattr(state, "db_manager", None),
            author_user_id=requester,
            session_locks=session_locks_of(state),
        ),
    )


async def checks_of_head(app: FastAPI, record: SessionRecord, repo: str, number: int) -> str:
    """What all the checks of a pull request's head commit say together: ``success``,
    ``failure`` or ``pending``; empty when there is none or GitHub cannot be read."""
    # A shared thread belongs to a guest: read as the member its last turn published for.
    last = last_limits(record)
    publisher = last.overlay.publish_as_user_id if last and last.overlay else None
    ctx = _adopted(app, record, publisher)
    target = _Target("ci_status", f"{repo}#{number}", 0, repo=repo, number=number)
    status, _, _ = await _check_github_ci_poll(
        ctx, await _adopted_git(ctx, target), repo, number, current_head=True
    )
    return {"failed": "failure", "completed": "success", "in_progress": "pending"}.get(status, "")


def _stored_target(ctx: _Watching, wait: SessionWait) -> _Target:
    seconds = max(1, wait.deadline - int(time.time()))
    if wait.kind not in FORGE_TARGETS:
        return _Target(wait.kind, wait.target, seconds)
    repo, number = _parse_repo_pr(wait.target)
    return _Target(
        wait.kind,
        wait.target,
        seconds,
        forge=str(wait.metadata.get("forge") or "") or _forge_kind(ctx, wait.target, repo),
        repo=repo,
        number=number,
        sha=str(wait.metadata.get("sha") or ""),
        since=int(wait.metadata.get("since") or wait.created_at),
    )


async def _adopted_git(ctx: _Watching, target: _Target) -> GitCredentialBundle:
    """The requester's git credentials, resolved again as for a turn of theirs."""
    org = ctx.session.tenant_org_id
    member = ctx.req.author_user_id or ctx.session.tenant_user_id
    preferences = await effective_settings(ctx.req.db_mgr, org, "user_preferences", member)
    return await resolve_session_git_credentials(
        user_id=member,
        org_id=org,
        git_engine=ctx.req.git_engine,
        db_mgr=ctx.req.db_mgr,
        user_overrides=preferences,
        repo=target.repo,
    )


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
            _start_watching(ctx, wait_id, target, git_bundle, _follow_up_of(ctx))
        text = _ARMED.get(kind, _ARMED_FORGE).format(
            kind=kind, identifier=target.identifier, seconds=target.seconds
        )
        return WaitOutcome(text, registered=True)

    return wait_for
