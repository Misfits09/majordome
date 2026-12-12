"""The per-turn collaborators the agent's tools call back into (sandbox, KB, skills, GitHub)."""

from __future__ import annotations

import asyncio
import logging
import re
import time
import uuid
from collections.abc import Awaitable, Callable
from typing import Any, TypedDict

from agent_core.context import current_execution_ctx

from api.services import repository_skills
from api.services.agent_sessions import BoundAgentSessions, session_agents_store
from api.services.artifacts import get_artifact_store
from api.services.forge_access import forge_access_of
from api.services.git_credentials import (
    GitCredentialBundle,
    inject_git_credentials_into_sandbox,
)
from api.services.git_gateway_env import github_api_url_of
from api.services.github_read_access import github_read_access
from api.services.github_watches import (
    AUTO_FIX_KEY,
    GithubWatchStore,
    pushed_head,
    remember_pushed_head,
    watch_callbacks,
)
from api.services.github_write_access import github_write_access
from api.services.harness.launch import (
    credential_health_callback,
    launch_callback,
    quota_callback,
    thread_callback,
)
from api.services.knowledge import search_knowledge
from api.services.mcp_runtime import McpToolProvider
from api.services.memory import MemoryService, configured_embedding_model
from api.services.plan_approval import plan_decision_reader
from api.services.process_tracker import ProcessTracker
from api.services.proposals import BoundProposals
from api.services.repo_setup import repository_devcontainer_image
from api.services.repository_setups import RepositorySetupStore
from api.services.repository_setups import prepare_folder as prepare_repository_folder
from api.services.sandbox_catalogue import SandboxCatalogue
from api.services.session_env import remember_agent_env
from api.services.session_files import BoundSessionFiles, turn_session_file_store
from api.services.session_support import choose_active_repository, remember_active_repository
from api.services.session_updates import publish_session_update
from api.services.settings import effective_settings
from api.services.skill_files import load_with_files
from api.services.skills import test_skill_execution
from api.services.skills_lookup import _find_visible_skill
from api.services.teams import turn_viewer
from api.services.tool_loading import (
    remember_guidance_read,
    remember_loaded,
    remember_skills_read,
)
from api.services.waits import get_wait_store, settle_waits
from api.turns.context import TurnContext, publisher_of
from api.turns.provisioning import provision_session_sandbox, run_repository_setup
from api.turns.remembered_approvals import remembered_approval_callbacks
from api.turns.shared import _background_tasks
from api.turns.subagent_callbacks import subagent_callbacks
from api.turns.subagent_wake import schedule_subagent_wake
from specifications.interfaces.agent import (
    FolderSetupOutcome,
    GithubAccess,
    SkillInstructions,
    TurnCallbacks,
    WaitOutcome,
)
from specifications.interfaces.events import EventType, SessionEvent
from specifications.interfaces.sandbox import SandboxDriverProtocol, SandboxStatus
from specifications.interfaces.session import (
    ArtifactStoreProtocol,
    SessionArtifact,
    SessionRecord,
)

logger = logging.getLogger(__name__)


def _schedule_time_wake(ctx: TurnContext, delay: float, wait_id: str = "") -> None:
    async def _wake() -> None:
        await asyncio.sleep(delay)
        if wait_id and ctx.req.event_bus:
            await ctx.req.event_bus.publish(
                SessionEvent(
                    session_id=ctx.session_id,
                    event_type=EventType.WAIT_COMPLETED,
                    payload={
                        "wait_id": wait_id,
                        "wait_type": "time",
                        "target": str(delay),
                        "status": "completed",
                        "summary": f"Timer delay of {delay}s expired.",
                    },
                )
            )
        from api.turns.tasks import _spawn_background_turn

        _spawn_background_turn(
            session_id=ctx.session_id,
            prompt=f"Timer delay of {delay}s expired. Resuming execution.",
            orchestrator=ctx.req.orchestrator,
            event_bus=ctx.req.event_bus,
            driver=ctx.req.driver,
            registry=ctx.req.registry,
            store=ctx.req.store,
            model=ctx.effective_model,
            git_engine=ctx.req.git_engine,
            db_mgr=ctx.req.db_mgr,
            concurrency_gate=ctx.req.concurrency_gate,
            session_locks=ctx.req.session_locks,
            synthetic_prompt=True,
            overlay=ctx.req.overlay,
        )

    task = asyncio.create_task(_wake())
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)


def _schedule_process_wake(
    ctx: TurnContext, identifier: str, timeout_seconds: int | None, wait_id: str = ""
) -> None:
    driver = ctx.req.driver
    if driver is None:
        return

    async def _wake() -> None:
        from agent_core.tools.processes import get_process, is_valid_id

        if not is_valid_id(identifier):
            logger.warning(
                "Refusing to schedule process wake for invalid process id: %s", identifier
            )
            return

        max_wait = float(timeout_seconds) if timeout_seconds else 600.0
        start = asyncio.get_running_loop().time()
        exited = False
        while (asyncio.get_running_loop().time() - start) < max_wait:
            await asyncio.sleep(2.0)
            try:
                info = await get_process(driver, ctx.session_id, identifier)
                if info is not None and not info.running:
                    exited = True
                    break
            except Exception as err:
                logger.warning("Error inspecting process %s: %s", identifier, err)
                break

        if wait_id and ctx.req.event_bus:
            await ctx.req.event_bus.publish(
                SessionEvent(
                    session_id=ctx.session_id,
                    event_type=EventType.WAIT_COMPLETED,
                    payload={
                        "wait_id": wait_id,
                        "wait_type": "process_exit",
                        "target": identifier,
                        "status": "completed" if exited else "timeout",
                        "summary": (
                            f"Background process {identifier} completed."
                            if exited
                            else f"Wait timeout of {int(max_wait)}s expired for process {identifier}."
                        ),
                    },
                )
            )

        from api.turns.tasks import _spawn_background_turn

        outcome = "completed" if exited else f"timed out after {int(max_wait)}s"
        _spawn_background_turn(
            session_id=ctx.session_id,
            prompt=f"Background process {identifier} {outcome}. Resuming execution.",
            orchestrator=ctx.req.orchestrator,
            event_bus=ctx.req.event_bus,
            driver=ctx.req.driver,
            registry=ctx.req.registry,
            store=ctx.req.store,
            model=ctx.effective_model,
            git_engine=ctx.req.git_engine,
            db_mgr=ctx.req.db_mgr,
            concurrency_gate=ctx.req.concurrency_gate,
            session_locks=ctx.req.session_locks,
            synthetic_prompt=True,
            overlay=ctx.req.overlay,
        )

    task = asyncio.create_task(_wake())
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)


# Right after a push GitHub takes a few seconds to create a commit's checks.
NO_CHECKS_GRACE_SECONDS = 15.0
NO_CHECKS_ATTEMPTS = 4


async def _ci_already_settled(
    ctx: TurnContext,
    git_bundle: GitCredentialBundle | None,
    repo: str,
    pr_num: int,
    expected_sha: str = "",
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
        status, summary, settled = await _check_github_ci_poll(
            ctx, git_bundle, repo, pr_num, expected_sha
        )
        if settled:
            return f"{summary} No wait was registered: act on this result now."
        if status not in ("none", "stale"):
            return None
        if attempt < NO_CHECKS_ATTEMPTS - 1:
            await asyncio.sleep(NO_CHECKS_GRACE_SECONDS)
    if status == "stale":
        return None
    return (
        f"{summary} No wait was registered: read the pull request's state "
        "(`github_pull_request`) and decide what to do instead of waiting for CI."
    )


async def _expected_head(ctx: TurnContext, repo: str, branch: str, sha: str | None) -> str:
    """The commit a CI wait is about: the one named, else the one the session last pushed.

    Read from the stored session, not the turn's snapshot: the push happened during this turn.
    """
    if sha:
        return sha
    record = await ctx.req.store.get_session(ctx.session_id)
    return pushed_head(record.metadata if record is not None else None, repo, branch)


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
    access_fn = _github_read_access(ctx, git_bundle)
    access = await access_fn(repo)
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
        if expected and not head_sha.startswith(expected) and not expected.startswith(head_sha):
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
    access_fn = _github_read_access(ctx, git_bundle)
    access = await access_fn(repo)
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


def _schedule_github_wake(
    ctx: TurnContext,
    target: str,
    identifier: str,
    timeout_seconds: int | None,
    git_bundle: GitCredentialBundle | None = None,
    wait_id: str = "",
    sha: str | None = None,
) -> None:
    max_wait = float(timeout_seconds) if timeout_seconds else 1800.0
    repo, pr_num = _parse_repo_pr(
        identifier,
        default_repo=str(ctx.session.metadata.get("github_repo") or "")
        if ctx.session.metadata
        else "",
    )

    async def _wake() -> None:
        poll_interval = 300.0
        start = asyncio.get_running_loop().time()
        while (asyncio.get_running_loop().time() - start) < max_wait:
            await asyncio.sleep(
                min(poll_interval, max_wait - (asyncio.get_running_loop().time() - start))
            )
            locks = ctx.req.session_locks
            if locks is not None and locks.is_locked(ctx.session_id):
                return
            store = GithubWatchStore(ctx.req.db_mgr)
            watches = await store.for_session(ctx.session.tenant_org_id, ctx.session_id)
            matching = [w for w in watches if w.target == identifier and w.active]
            if not matching:
                return

            if pr_num is not None:
                if target == "ci_status":
                    status, summary, should_wake = await _check_github_ci_poll(
                        ctx, git_bundle, repo, pr_num, sha or ""
                    )
                elif target == "review":
                    status, summary, should_wake = await _check_github_review_poll(
                        ctx, git_bundle, repo, pr_num
                    )
                else:
                    status, summary, should_wake = "", "", False

                if should_wake:
                    for w in matching:
                        await store.record_delivery(
                            w, {"status": status, "summary": summary}, woke=True, finished=True
                        )
                    await settle_waits(
                        get_wait_store(ctx.req.db_mgr),
                        ctx.session_id,
                        ctx.session.tenant_org_id,
                        status="completed",
                        kind=target,
                        target=identifier,
                    )
                    await ctx.req.event_bus.publish(
                        SessionEvent(
                            session_id=ctx.session_id,
                            event_type=EventType.WAIT_COMPLETED,
                            payload={
                                "wait_id": wait_id or f"poll_{uuid.uuid4().hex[:8]}",
                                "wait_type": target,
                                "target": identifier,
                                "status": status,
                                "summary": summary,
                            },
                        )
                    )
                    from api.turns.tasks import _spawn_background_turn

                    _spawn_background_turn(
                        session_id=ctx.session_id,
                        prompt=(
                            f"{target} update for {identifier}: {summary} "
                            "Proceed with the next steps."
                        ),
                        orchestrator=ctx.req.orchestrator,
                        event_bus=ctx.req.event_bus,
                        driver=ctx.req.driver,
                        registry=ctx.req.registry,
                        store=ctx.req.store,
                        model=ctx.effective_model,
                        git_engine=ctx.req.git_engine,
                        db_mgr=ctx.req.db_mgr,
                        concurrency_gate=ctx.req.concurrency_gate,
                        session_locks=ctx.req.session_locks,
                        synthetic_prompt=True,
                        overlay=ctx.req.overlay,
                    )
                    return

        from api.turns.tasks import _spawn_background_turn

        store = GithubWatchStore(ctx.req.db_mgr)
        watches = await store.for_session(ctx.session.tenant_org_id, ctx.session_id)
        matching = [w for w in watches if w.target == identifier and w.active]
        for w in matching:
            await store.record_delivery(
                w,
                {"status": "timeout", "summary": f"Wait timeout of {int(max_wait)}s expired"},
                woke=True,
                finished=True,
            )
        await ctx.req.event_bus.publish(
            SessionEvent(
                session_id=ctx.session_id,
                event_type=EventType.WAIT_COMPLETED,
                payload={
                    "wait_id": wait_id or f"timeout_{uuid.uuid4().hex[:8]}",
                    "wait_type": target,
                    "target": identifier,
                    "status": "timeout",
                    "summary": f"Wait timeout of {int(max_wait)}s expired for {target} on {identifier}.",
                },
            )
        )
        _spawn_background_turn(
            session_id=ctx.session_id,
            prompt=(
                f"Wait timeout of {int(max_wait)}s expired for {target} on {identifier}. "
                "Resuming execution to verify status directly."
            ),
            orchestrator=ctx.req.orchestrator,
            event_bus=ctx.req.event_bus,
            driver=ctx.req.driver,
            registry=ctx.req.registry,
            store=ctx.req.store,
            model=ctx.effective_model,
            git_engine=ctx.req.git_engine,
            db_mgr=ctx.req.db_mgr,
            concurrency_gate=ctx.req.concurrency_gate,
            session_locks=ctx.req.session_locks,
            synthetic_prompt=True,
            overlay=ctx.req.overlay,
        )

    task = asyncio.create_task(_wake())
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)


def _parse_repo_pr(identifier: str, default_repo: str = "") -> tuple[str, int | None]:
    clean = identifier.strip()
    m = re.match(r"^https?://[^/]+/([^/]+/[^/]+)/pull/(\d+)", clean, re.IGNORECASE)
    if m:
        return m.group(1).lower(), int(m.group(2))
    m = re.match(r"^([^#/]+/[^#/]+)#(\d+)$", clean)
    if m:
        return m.group(1).lower(), int(m.group(2))
    m = re.match(r"^#?(\d+)$", clean)
    if m:
        return default_repo.lower(), int(m.group(1))
    if "/" in clean and "#" not in clean:
        return clean.lower(), None
    return clean.lower(), None


def _normalize_wait(
    target: str, identifier: str, timeout_seconds: int | None, default_repo: str
) -> tuple[str, int | None, str, int]:
    """The repository and pull request (for GitHub waits), the normalized target and timeout."""
    if target in ("ci_status", "review"):
        repo, pr_num = _parse_repo_pr(identifier, default_repo=default_repo)
        normalized = f"{repo}#{pr_num}" if pr_num is not None else repo
        return repo, pr_num, normalized, max(30, min(timeout_seconds or 1800, 7200))
    if target == "time":
        seconds = float(identifier) if identifier.replace(".", "", 1).isdigit() else 30.0
        delay = max(1.0, min(seconds, 86400.0))
        return "", None, str(delay), int(delay)
    return "", None, identifier, max(5, min(timeout_seconds or 600, 3600))


async def _persist_wait(
    ctx: TurnContext, wait_id: str, target: str, identifier: str, seconds: int, sha: str | None
) -> None:
    """Record the wait durably, replacing an earlier one on the same target."""
    if not ctx.req.db_mgr:
        return
    try:
        from api.services.waits import PostgresWaitStore, SessionWait

        waits = PostgresWaitStore(ctx.req.db_mgr)
        # One wait per target: a second wait_for on the same pull request replaces the first
        # instead of waking the session twice.
        await settle_waits(
            waits,
            ctx.session_id,
            ctx.session.tenant_org_id,
            status="cancelled",
            kind=target,
            target=identifier,
        )
        await waits.create_wait(
            SessionWait(
                id=wait_id,
                session_id=ctx.session_id,
                tenant_org_id=ctx.session.tenant_org_id,
                kind=target,
                target=identifier,
                deadline=int(time.time()) + seconds,
                status="waiting",
                metadata={"sha": sha} if sha else {},
            )
        )
    except Exception as err:
        logger.warning("Could not persist durable wait %s: %s", wait_id, err)


def _arm_wake(
    ctx: TurnContext | None,
    target: str,
    identifier: str,
    timeout: int,
    wait_id: str,
    git_bundle: GitCredentialBundle | None,
    sha: str | None,
) -> str:
    """Start what will wake the session, and say so to the agent."""
    if target in ("ci_status", "review"):
        if ctx is not None:
            _schedule_github_wake(
                ctx, target, identifier, timeout, git_bundle=git_bundle, wait_id=wait_id, sha=sha
            )
        return (
            f"Waiting for {target} on {identifier} (timeout: {timeout}s). Turn paused; "
            "will automatically wake upon webhook arrival or timeout."
        )
    if target == "time":
        if ctx is not None:
            _schedule_time_wake(ctx, float(identifier), wait_id=wait_id)
        return f"Waiting for timer delay of {identifier}s. Turn paused; will wake after delay."
    if target == "subagent":
        if ctx is not None:
            schedule_subagent_wake(ctx, identifier, timeout, wait_id)
        return (
            f"Waiting for subagent {identifier} (timeout: {timeout}s). Turn paused; it wakes "
            "with the subagent's report."
        )
    if target == "process_exit":
        if ctx is not None:
            _schedule_process_wake(ctx, identifier, timeout, wait_id=wait_id)
        return (
            f"Waiting for background process {identifier} to exit. Turn paused; "
            "will wake when process completes."
        )
    return f"Waiting for {target} ({identifier}). Turn entering waiting state."


def _build_wait_for(
    session_id: str,
    event_bus: Any,
    github_watch: Any,
    ctx: TurnContext | None = None,
    git_bundle: GitCredentialBundle | None = None,
) -> Callable[[str, str, int | None, str | None], Awaitable[WaitOutcome]]:
    async def wait_for(
        target: str, identifier: str, timeout_seconds: int | None, sha: str | None = None
    ) -> WaitOutcome:
        wait_id = f"wait_{uuid.uuid4().hex[:12]}"
        default_repo = ""
        if ctx is not None and ctx.session.metadata:
            default_repo = str(ctx.session.metadata.get("github_repo") or "")

        repo, pr_num, norm_identifier, effective_timeout = _normalize_wait(
            target, identifier, timeout_seconds, default_repo
        )

        if target == "ci_status" and pr_num is not None and ctx is not None:
            if settled := await _ci_already_settled(ctx, git_bundle, repo, pr_num, sha or ""):
                return WaitOutcome(settled, registered=False)
        reason = f"{target} on {norm_identifier}"
        payload: dict[str, Any] = {
            "wait_id": wait_id,
            "wait_type": target,
            "target": norm_identifier,
            "timeout_seconds": effective_timeout,
            "reason": reason,
        }
        if sha:
            payload["sha"] = sha
        await event_bus.publish(
            SessionEvent(session_id=session_id, event_type=EventType.WAIT_STARTED, payload=payload)
        )
        if ctx is not None:
            ctx.state.is_waiting = True
            ctx.state.wait_target = reason
            ctx.state.wait_summary = f"Waiting for {reason}. Durable wait registered; turn paused."
            await _persist_wait(ctx, wait_id, target, norm_identifier, effective_timeout, sha)
        if target in ("ci_status", "review"):
            branch = ctx.session.git_branch if (ctx is not None and pr_num is None) else None
            await github_watch(repo, pr_num, branch=branch, wake=True)
        message = _arm_wake(
            ctx, target, norm_identifier, effective_timeout, wait_id, git_bundle, sha
        )
        return WaitOutcome(message, registered=True)

    return wait_for


def _truncate_artifact_preview(text: str, max_len: int = 500) -> str:
    if len(text) <= max_len:
        return text
    return text[:max_len] + "..."


def _make_artifact_callbacks(
    art_store: ArtifactStoreProtocol,
    event_bus: Any,
    session_id: str,
) -> tuple[
    Callable[[SessionArtifact], Awaitable[SessionArtifact]],
    Callable[[str, str, str, str], Awaitable[SessionArtifact | None]],
]:
    async def _create(artifact: SessionArtifact) -> SessionArtifact:
        saved = await art_store.create_artifact(artifact)
        if event_bus:
            await event_bus.publish(
                SessionEvent(
                    session_id=session_id,
                    event_type=EventType.ARTIFACT_CREATED,
                    payload={
                        "id": saved.id,
                        "title": saved.title,
                        "filename": saved.filename,
                        "artifact_type": saved.artifact_type,
                        "version": saved.version,
                        "content": _truncate_artifact_preview(saved.content),
                        "metadata": saved.metadata,
                        "created_at": saved.created_at,
                    },
                ),
            )
        return saved

    async def _update(
        target_session_id: str, artifact_id: str, target_org: str, content: str
    ) -> SessionArtifact | None:
        updated = await art_store.update_artifact(
            target_session_id, artifact_id, target_org, content
        )
        if updated and event_bus:
            await event_bus.publish(
                SessionEvent(
                    session_id=session_id,
                    event_type=EventType.ARTIFACT_UPDATED,
                    payload={
                        "id": updated.id,
                        "title": updated.title,
                        "filename": updated.filename,
                        "artifact_type": updated.artifact_type,
                        "version": updated.version,
                        "content": _truncate_artifact_preview(updated.content),
                        "updated_at": updated.updated_at,
                    },
                ),
            )
        return updated

    return _create, _update


async def repository_extras(
    db_mgr: Any,
    store: Any,
    driver: SandboxDriverProtocol,
    session_id: str,
    org_id: str,
    folder: str,
    sandbox_cfg: dict[str, Any],
    general: dict[str, Any],
) -> list[str]:
    """What a fresh clone brings besides its files: the dev container image the session switches
    to (``sandboxes.use_devcontainer_image``) and the repository's skills
    (``general.repository_skills``), as notes for the clone's result."""
    notes: list[str] = []
    if sandbox_cfg.get("use_devcontainer_image", True):
        if switched := await _switch_to_devcontainer_image(
            db_mgr, store, driver, session_id, org_id, folder, sandbox_cfg
        ):
            notes.append(switched)
    if general.get("repository_skills", True):
        found = await repository_skills.discover(driver, session_id, folder)
        if found:
            await store.mutate_session(session_id, org_id, repository_skills.remember(found))
            notes.append(repository_skills.describe(found, folder))
    return notes


async def _switch_to_devcontainer_image(
    db_mgr: Any,
    store: Any,
    driver: SandboxDriverProtocol,
    session_id: str,
    org_id: str,
    folder: str,
    sandbox_cfg: dict[str, Any],
) -> str | None:
    """Run the session on the image the repository's dev container names, when the
    organization's sandbox catalogue offers it. The workspace volume is kept; the sandbox
    restarts on the new image at the next command."""
    image = await repository_devcontainer_image(driver, session_id, folder)
    record = await store.get_session(session_id, include_history=False)
    if not image or record is None or record.container_image == image:
        return None
    allowed = [str(p) for p in sandbox_cfg.get("allowed_images") or ()]
    if not await SandboxCatalogue(db_mgr).image_is_offered(org_id, image, allowed):
        return (
            f"{folder}'s dev container uses the image {image}, which your organization's sandbox "
            "catalogue does not offer: the sandbox keeps its image."
        )

    def use_image(stored: SessionRecord) -> None:
        stored.container_image = image
        stored.sandbox_status = SandboxStatus.HIBERNATED

    await store.mutate_session(session_id, org_id, use_image)
    await driver.hibernate_sandbox(session_id)
    return (
        f"The sandbox now runs {folder}'s dev container image ({image}); it restarts on it at "
        "your next command, with the workspace as it is."
    )


async def turn_session_files(db_mgr: Any, session_id: str, org_id: str) -> BoundSessionFiles:
    """The session's durable files, bounded by ``general.session_files_max_mb``."""
    return BoundSessionFiles(await turn_session_file_store(db_mgr, org_id), session_id, org_id)


def _agent_sessions(ctx: TurnContext) -> BoundAgentSessions | None:
    """The agent's other sessions, when its ``reads_agent_sessions`` switch is on."""
    agent_id = ctx.binding.id
    if not ctx.binding.policy.reads_agent_sessions or not agent_id:
        return None
    return BoundAgentSessions(
        participation=session_agents_store(ctx.req.db_mgr),
        sessions=ctx.req.store,
        audit=ctx.audit,
        org_id=ctx.session.tenant_org_id,
        agent_id=agent_id,
        current_session_id=ctx.session_id,
        actor_user_id=publisher_of(ctx),
    )


def _proposals(ctx: TurnContext) -> BoundProposals | None:
    """Staging changes to the agent's instructions and skills, when its switch is on."""
    agent_id = ctx.binding.id
    if not ctx.binding.policy.proposes_changes or not agent_id:
        return None
    return BoundProposals(
        db_mgr=ctx.req.db_mgr,
        org_id=ctx.session.tenant_org_id,
        agent_id=agent_id,
        session_id=ctx.session_id,
        requested_by=publisher_of(ctx),
        audit=ctx.audit,
    )


async def build_turn_callbacks(
    ctx: TurnContext, git_bundle: GitCredentialBundle, mcp_tools: McpToolProvider | None
) -> TurnCallbacks:
    """Bind this turn's tools to its session, organization and credentials."""
    req, session, binding = ctx.req, ctx.session, ctx.binding
    store, event_bus, db_mgr, driver = req.store, req.event_bus, req.db_mgr, req.driver

    async def ensure_sandbox(target_session_id: str) -> None:
        assert driver is not None
        await provision_session_sandbox(
            store=store,
            driver=driver,
            event_bus=event_bus,
            db_mgr=db_mgr,
            git_engine=req.git_engine,
            session_id=target_session_id,
            binding=binding,
            egress_allowed_cidrs=ctx.governance.egress.allowed_cidrs,
            block_internal_subnets=ctx.governance.egress.block_internal_subnets,
            fallback_user=session.tenant_user_id,
            fallback_org=session.tenant_org_id,
        )
        publisher = publisher_of(ctx)
        if publisher != session.tenant_user_id:
            # Provisioning sets the owner's git access up; this turn publishes as its requester.
            await inject_git_credentials_into_sandbox(
                driver,
                target_session_id,
                git_bundle,
                org_id=session.tenant_org_id,
                user_id=publisher,
                api_url=github_api_url_of(req.git_engine),
            )

    async def rename(target_session_id: str, new_title: str) -> None:

        def set_title(record: SessionRecord) -> None:
            record.title = new_title

        if await store.mutate_session(target_session_id, session.tenant_org_id, set_title):
            await publish_session_update(
                event_bus, target_session_id, session.tenant_org_id, {"title": new_title}
            )

    async def kb_search(query: str, kb_id: str | None = None, limit: int = 5) -> str:
        if not db_mgr:
            return f"No knowledge base entries matched '{query}'."
        memory_settings = await effective_settings(db_mgr, session.tenant_org_id, "memory")
        viewer = await turn_viewer(
            db_mgr,
            session.tenant_org_id,
            session.tenant_user_id,
            binding.policy.attribution.team_id,
        )
        async with db_mgr.session(tenant_org_id=session.tenant_org_id) as db_session:
            return await search_knowledge(
                db_session,
                org_id=session.tenant_org_id,
                user_id=session.tenant_user_id,
                query_text=query,
                kb_ref=kb_id,
                limit=limit,
                allowed_kb_ids=binding.knowledge_base_ids,
                embedding_model=configured_embedding_model(memory_settings),
                team_ids=tuple(sorted(viewer.teams)),
            )

    async def execute_skill(skill_name: str, args: dict[str, Any]) -> str | SkillInstructions:
        skill = await _find_visible_skill(
            db_mgr,
            session.tenant_org_id,
            session.tenant_user_id,
            skill_name,
            allowed_ids=binding.skill_ids,
            agent_team_id=binding.policy.attribution.team_id,
        )
        if skill is None:
            # A skill of a repository the session cloned (``.majordome/skills``), read now.
            record = await store.get_session(ctx.session_id, include_history=False)
            if text := await repository_skills.read_skill(driver, record, skill_name):
                return SkillInstructions(skill_name, text)
            return f"Skill '{skill_name}' not found."
        if skill.runtime == "python" and skill.code:
            # Only code needs the sandbox; an instructions skill is just read back.
            if driver is not None:
                await ensure_sandbox(ctx.session_id)
            ok, out, _, _ = await test_skill_execution(
                driver, ctx.session_id, skill_name, skill.code, args
            )
            return out if ok else f"Skill execution error: {out}"
        if not skill.body.strip():
            return f"Skill '{skill_name}' has no content."
        text = await load_with_files(
            db_mgr,
            session.tenant_org_id,
            skill.id,
            skill_name,
            skill.body,
            driver=driver,
            session_id=ctx.session_id,
            prepare=ensure_sandbox,
        )
        return SkillInstructions(skill_name, text)

    github_watch, github_unwatch = watch_callbacks(
        GithubWatchStore(db_mgr),
        session.tenant_org_id,
        ctx.session_id,
        session.tenant_user_id,
        # A session a trigger started wakes on its pull request's CI and reviews only when the
        # trigger opted in (``auto_fix``); otherwise they are shown at its next turn.
        may_wake=(session.metadata or {}).get(AUTO_FIX_KEY, True) is not False,
    )

    sandbox_settings = await effective_settings(db_mgr, session.tenant_org_id, "sandboxes")

    async def processes_changed(target_session_id: str) -> None:
        await ProcessTracker.for_app(db_mgr, event_bus).refresh(
            target_session_id,
            session.tenant_org_id,
            driver,
            keepalive_seconds=float(sandbox_settings["process_keepalive_minutes"]) * 60,
        )

    wait_for = _build_wait_for(
        ctx.session_id, event_bus, github_watch, ctx=ctx, git_bundle=git_bundle
    )
    art_store = get_artifact_store(db_mgr)
    _create_artifact, _update_artifact = _make_artifact_callbacks(
        art_store, event_bus, ctx.session_id
    )
    session_files = await turn_session_files(db_mgr, ctx.session_id, session.tenant_org_id)
    agent_sessions = _agent_sessions(ctx)
    proposals = _proposals(ctx)

    # (`bind_context_memory_callbacks` in main.py); it resolves the tenant from the turn's
    # execution context, so every path (web, Slack, webhooks) shares it.
    return TurnCallbacks(
        ensure_sandbox=ensure_sandbox if driver else None,
        rename=rename,
        kb_search=kb_search,
        execute_skill=execute_skill,
        external_tools=mcp_tools,
        github_access=_github_read_access(ctx, git_bundle),
        github_write_access=_github_write_access(ctx, git_bundle),
        forge_access=forge_access_of(git_bundle),
        github_watch=github_watch,
        github_unwatch=github_unwatch,
        wait_for=wait_for,
        create_artifact=_create_artifact,
        update_artifact=_update_artifact,
        get_artifact=art_store.get_artifact,
        list_artifacts=art_store.list_artifacts,
        session_files=session_files,
        agent_sessions=agent_sessions,
        proposals=proposals,
        plan_decision=plan_decision_reader(
            store,
            db_mgr,
            session.tenant_org_id,
            binding.policy.attribution.requester_user_id or session.tenant_user_id,
        ),
        **_session_record_callbacks(ctx),
        **remembered_approval_callbacks(ctx),
        processes_changed=processes_changed if driver else None,
        max_background_processes=int(sandbox_settings["max_background_processes"]),
        **await subagent_callbacks(ctx),
        redact_tool_output=ctx.redactor.redact_text
        if getattr(ctx, "redactor", None) is not None
        else None,
        **_harness_callbacks(ctx),
    )


def _harness_callbacks(ctx: TurnContext) -> dict[str, Any]:
    """An external harness's launch, thread and quota collaborators (none for the native loop)."""
    if ctx.binding.policy.harness is None:
        return {}
    return {
        "harness_launch": launch_callback(ctx),
        "harness_thread": thread_callback(ctx),
        "harness_quota": quota_callback(ctx),
        "harness_credential_health": credential_health_callback(ctx),
    }


class _SessionRecordCallbacks(TypedDict):
    repository_cloned: Callable[[str, str], Awaitable[str | None]] | None
    active_repository_chosen: Callable[[str, str], Awaitable[None]] | None
    tools_loaded: Callable[[str, list[str]], Awaitable[None]]
    guidance_read: Callable[[str, dict[str, str]], Awaitable[None]]
    skills_read: Callable[[str, dict[str, str]], Awaitable[None]]
    agent_env_changed: Callable[[str, dict[str, str]], Awaitable[None]]
    branch_published: Callable[[str, str, str, str], Awaitable[None]]
    prepare_folder: Callable[[str, str], Awaitable[FolderSetupOutcome | None]] | None


def _session_record_callbacks(ctx: TurnContext) -> _SessionRecordCallbacks:
    """What the turn's tools record on the session for its later turns."""
    req, session = ctx.req, ctx.session
    store, driver, org = req.store, req.driver, session.tenant_org_id

    async def repository_cloned(target_session_id: str, folder: str) -> str | None:
        assert driver is not None
        await remember_active_repository(store, target_session_id, org, folder)
        notes: list[str] = []
        sandbox_cfg = await effective_settings(req.db_mgr, org, "sandboxes")
        if sandbox_cfg.get("run_repo_setup"):
            setup_res = await run_repository_setup(driver, target_session_id, folder, req.event_bus)
            if setup_res:
                notes.append(setup_res)
        if proj_mem := await _recall_project_memory_for_repo(
            req.db_mgr, org, session.tenant_user_id, folder
        ):
            notes.append(proj_mem)
        general = await effective_settings(req.db_mgr, org, "general")
        notes.extend(
            await repository_extras(
                req.db_mgr, store, driver, target_session_id, org, folder, sandbox_cfg, general
            )
        )
        try:
            from agent_core.tools.builtin.workspace import sync_workspace_manifest

            await sync_workspace_manifest(driver, target_session_id, active_repo=folder)
        except Exception:
            pass
        return "\n\n".join(notes) if notes else None

    async def active_repository_chosen(target_session_id: str, folder: str) -> None:
        await choose_active_repository(store, target_session_id, org, folder)

    async def tools_loaded(target_session_id: str, names: list[str]) -> None:
        await store.mutate_session(target_session_id, org, remember_loaded(names))

    async def guidance_read(target_session_id: str, read: dict[str, str]) -> None:
        await store.mutate_session(target_session_id, org, remember_guidance_read(read))

    async def skills_read(target_session_id: str, read: dict[str, str]) -> None:
        await store.mutate_session(target_session_id, org, remember_skills_read(read))

    async def agent_env_changed(target_session_id: str, env: dict[str, str]) -> None:
        await remember_agent_env(store, target_session_id, org, env)

    async def branch_published(target_session_id: str, repo: str, branch: str, sha: str) -> None:
        await store.mutate_session(target_session_id, org, remember_pushed_head(repo, branch, sha))

    async def prepare_folder(target_session_id: str, folder: str) -> FolderSetupOutcome | None:
        assert driver is not None
        setups = await RepositorySetupStore(req.db_mgr).list(org)
        if not setups:
            return None
        exec_ctx = current_execution_ctx.get()
        env = dict(exec_ctx.agent_env) if exec_ctx is not None else {}
        return await prepare_repository_folder(driver, target_session_id, setups, folder, env)

    return _SessionRecordCallbacks(
        repository_cloned=repository_cloned if driver else None,
        active_repository_chosen=active_repository_chosen if driver else None,
        tools_loaded=tools_loaded,
        guidance_read=guidance_read,
        skills_read=skills_read,
        agent_env_changed=agent_env_changed,
        branch_published=branch_published,
        prepare_folder=prepare_folder if driver else None,
    )


def _github_read_access(
    ctx: TurnContext, git_bundle: GitCredentialBundle
) -> Callable[..., Awaitable[GithubAccess]]:
    """Credential for read-only GitHub tools: the App installation for the requested repository
    when it may act on it, else the member's linked token (``github_read_access``)."""

    async def access(repository: str | None = None) -> GithubAccess:
        return await github_read_access(
            ctx.req.git_engine, ctx.req.db_mgr, ctx.session.tenant_org_id, git_bundle, repository
        )

    return access


def _github_write_access(
    ctx: TurnContext, git_bundle: GitCredentialBundle
) -> Callable[[str], Awaitable[GithubAccess]]:
    """Who changes things on GitHub for this turn (``services/github_write_access.py``)."""

    async def access(repository: str) -> GithubAccess:
        return await github_write_access(
            repository,
            engine=ctx.req.git_engine,
            db_mgr=ctx.req.db_mgr,
            org=ctx.session.tenant_org_id,
            publishes_as_member=ctx.binding.policy.git.publishes_as_member,
            git_bundle=git_bundle,
        )

    return access


async def _recall_project_memory_for_repo(
    db_mgr: Any,
    org: str,
    user_id: str,
    folder: str,
) -> str | None:
    """Recall learned project memories (build/test/lint commands) for the cloned repository (Item I1)."""
    if db_mgr is None:
        return None
    repo_name = folder.rstrip("/").split("/")[-1]
    mem_service = MemoryService(db_mgr)
    try:
        records = await mem_service.recall(
            org_id=org,
            user_id=user_id,
            query=f"{repo_name} build test lint setup command",
            limit=5,
        )
        repo_memories = [r for r in records if repo_name.lower() in r.content.lower()]
        if not repo_memories:
            return None
        lines = [f"Project memory for {repo_name}:"]
        for r in repo_memories:
            lines.append(f"- [{r.kind}] {r.content}")
        return "\n".join(lines)
    except Exception:
        return None
