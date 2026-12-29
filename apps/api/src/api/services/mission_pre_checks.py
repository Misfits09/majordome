"""A mission's pre-checks: its owner's commands, run by the platform before the agent's first step.

The run's turn calls the step ``pre_check_step`` makes once its sandbox is up and before the
model is asked anything (``TurnRequest.workspace_step``). A command may run the pull request's own
code (its linter, its tests), so the step works in a sandbox of its own, made for this run and
deleted after it: nothing that code leaves behind reaches the agent that reviews it or the next
run's pre-checks, and nothing an agent did reaches these. It checks the head out there, runs each
command with ``BASE_SHA`` and ``HEAD_SHA``, keeps exit codes and clamped output on the run's item, where the
agent cannot reach them, and hands the agent a bounded note of the results. Whether the check
passes is decided from the item (``mission_checks.verdict``), never from what the agent says.
"""

from __future__ import annotations

import logging
import shlex
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Any

from agent_core.tools.clamp import clamp_output
from agent_core.tools.repository import (
    CLONE_TIMEOUT_SECONDS,
    ensure_git_available,
    parse_repository,
    validate_branch,
)
from fastapi import FastAPI

from api.services.mission_checks import PRE_CHECKS_KEY, checks_commit
from api.services.mission_records import RunStore
from api.services.opened_repositories import (
    OPENED_REPOSITORIES_KEY,
    opened_entries,
    run_repositories,
)
from api.services.outside_text import outside_block
from api.services.sandbox_network import NETWORK_ACCESS_KEY
from api.services.session_purge import purge_session
from specifications.interfaces.automation import (
    MAX_PRE_CHECK_OUTPUT_CHARS,
    PRE_CHECK_TIMEOUT_SECONDS,
    Mission,
    PreCheck,
    TriggerEvent,
)
from specifications.interfaces.sandbox import SandboxDriverProtocol, SandboxStatus
from specifications.interfaces.session import SessionRecord, SessionSource

logger = logging.getLogger(__name__)

SCRATCH = "/tmp/majordome-pre-checks"
_BASE_MARKER = "BASE_SHA="

PreCheckStep = Callable[
    [SandboxDriverProtocol, Callable[[str], Awaitable[None]], str], Awaitable[str]
]


def pre_check_step(
    app: FastAPI, mission: Mission, event: TriggerEvent, run_id: str
) -> PreCheckStep | None:
    """The run's pre-check step, or ``None`` when the mission has none or the event names no
    pull request's commit to run them on."""
    if not mission.pre_checks or not checks_commit(event) or not event.number:
        return None
    checks = mission.pre_checks

    async def step(
        driver: SandboxDriverProtocol,
        ensure_sandbox: Callable[[str], Awaitable[None]],
        session_id: str,
    ) -> str:
        async with _own_sandbox(app, mission, event, session_id, run_id) as sandbox_id:
            await ensure_sandbox(sandbox_id)
            results, base_sha = await run_pre_checks(driver, sandbox_id, checks, event)
        await RunStore(getattr(app.state, "db_manager", None)).note(
            mission.org_id, run_id, PRE_CHECKS_KEY, results
        )
        return pre_check_note(results, event, base_sha)

    return step


@asynccontextmanager
async def _own_sandbox(
    app: FastAPI, mission: Mission, event: TriggerEvent, session_id: str, run_id: str
) -> AsyncIterator[str]:
    """A session for the pre-checks alone, and its sandbox, both deleted at the end. A session
    and not a bare sandbox: the git gateway, the quota, the idle reaper and the workspace release
    all go by sessions, so one left by a server that stopped is cleaned like any other."""
    store = app.state.session_store
    run_session = await store.get_session(session_id, include_history=False)
    owner = run_session.tenant_user_id if run_session is not None else mission.run_as
    sandbox_id = f"{run_id}_checks"
    record = SessionRecord(
        session_id=sandbox_id,
        tenant_org_id=mission.org_id,
        tenant_user_id=owner,
        title=f"{mission.name} · pre-checks"[:120],
        source=SessionSource.SCHEDULED,
        sandbox_status=SandboxStatus.NON_EXISTENT,
        metadata={
            OPENED_REPOSITORIES_KEY: opened_entries(run_repositories(mission, event), event.branch),
            **({"sandbox_id": mission.sandbox_type} if mission.sandbox_type else {}),
            NETWORK_ACCESS_KEY: mission.network_access,
        },
    )
    await store.create_session(record)
    try:
        yield sandbox_id
    finally:
        try:
            await purge_session(app.state, record)
        except Exception as err:  # the results stand; the session's own cleanup takes over
            logger.warning("Pre-check sandbox %s was not deleted: %s", sandbox_id, err)


def _checkout_command(event: TriggerEvent, folder: str) -> str:
    """A fresh blobless clone at the pull request's head, printing where it branched off."""
    url = shlex.quote(parse_repository(event.repository).url)
    head = shlex.quote(event.head_sha)
    bases = [event.base_sha] if event.base_sha else []
    if event.base_branch:
        bases.append(f"origin/{validate_branch(event.base_branch)}")
    merge_base = " || ".join(f"git merge-base {shlex.quote(b)} {head} 2>/dev/null" for b in bases)
    target = shlex.quote(folder)
    return (
        f"rm -rf {target} && git clone --quiet --filter=blob:none --no-checkout {url} {target} "
        f"&& cd {target} && (git fetch --quiet origin {head} "
        f"|| git fetch --quiet origin +refs/pull/{int(event.number)}/head) "
        f"&& git checkout --quiet --detach {head} "
        f'&& echo "{_BASE_MARKER}$({merge_base or "true"})"'
    )


def _could_not_run(checks: tuple[PreCheck, ...], why: str) -> list[dict[str, Any]]:
    output = clamp_output(why, max_bytes=MAX_PRE_CHECK_OUTPUT_CHARS)
    return [{"name": c.name, "exit_code": -1, "output": output} for c in checks]


async def run_pre_checks(
    driver: SandboxDriverProtocol,
    session_id: str,
    checks: tuple[PreCheck, ...],
    event: TriggerEvent,
) -> tuple[list[dict[str, Any]], str]:
    """Each check's ``{name, exit_code, output}`` (``-1``: it could not run or timed out), and
    the base commit they ran against."""
    if (missing := await ensure_git_available(driver, session_id)) is not None:
        return _could_not_run(checks, f"The pull request could not be checked out: {missing}."), ""
    folder = f"{SCRATCH}/{event.repository.rsplit('/', 1)[-1]}"
    try:
        command = _checkout_command(event, folder)
        checkout = await driver.exec_command(
            session_id, command, workdir="/", timeout_seconds=CLONE_TIMEOUT_SECONDS
        )
    except Exception as err:  # an invalid name or branch, or a sandbox that failed
        logger.warning("Pre-check checkout in %s failed: %s", session_id, err)
        return _could_not_run(checks, f"The pull request could not be checked out ({err})."), ""
    if checkout.exit_code != 0:
        why = f"The pull request could not be checked out:\n{checkout.stdout}{checkout.stderr}"
        return _could_not_run(checks, why), ""
    base_sha = next(
        (
            line.removeprefix(_BASE_MARKER).strip()
            for line in reversed((checkout.stdout or "").splitlines())
            if line.startswith(_BASE_MARKER)
        ),
        "",
    )
    if not base_sha:
        # A command given an empty base compares nothing, and most then find nothing wrong.
        why = "The commit the pull request branched off could not be found."
        return _could_not_run(checks, why), ""
    env = {"BASE_SHA": base_sha, "HEAD_SHA": event.head_sha}
    return [await _run_one(driver, session_id, folder, check, env) for check in checks], base_sha


async def _run_one(
    driver: SandboxDriverProtocol,
    session_id: str,
    folder: str,
    check: PreCheck,
    env: dict[str, str],
) -> dict[str, Any]:
    try:
        result = await driver.exec_command(
            session_id,
            check.command,
            workdir=folder,
            timeout_seconds=PRE_CHECK_TIMEOUT_SECONDS,
            env=env,
        )
    except Exception as err:
        printed = f"{getattr(err, 'stdout', '') or ''}{getattr(err, 'stderr', '') or ''}"
        why = f"{printed}\n{err}".strip()
        return {"name": check.name, "exit_code": -1, "output": _clamped(why)}
    printed = f"{result.stdout or ''}{result.stderr or ''}"
    return {"name": check.name, "exit_code": result.exit_code, "output": _clamped(printed)}


def _clamped(text: str) -> str:
    return clamp_output(
        text.strip(),
        max_lines=60,
        max_bytes=MAX_PRE_CHECK_OUTPUT_CHARS,
        head_lines=20,
        tail_lines=35,
        hint="print less to see the rest",
    )


def pre_check_note(results: list[dict[str, Any]], event: TriggerEvent, base_sha: str) -> str:
    """What the agent reads of the pre-checks: each one's outcome and its clamped output."""
    where = f"`{event.head_sha[:12]}`" + (f" (base `{base_sha[:12]}`)" if base_sha else "")
    lines = [
        f"[Pre-checks] Before your turn the platform ran the mission's pre-checks on "
        f"{event.repository} at {where}. Their results are final: a failed one fails the "
        "check whatever you conclude, so do not run them again; review the rest."
    ]
    for result in results:
        code = result.get("exit_code")
        outcome = (
            "passed" if code == 0 else ("could not run" if code == -1 else f"failed (exit {code})")
        )
        output = str(result.get("output") or "").strip()
        lines.append(
            f"- `{result.get('name')}` {outcome}"
            # Already clamped; printed by the pull request's own code.
            + (f":\n{outside_block('its output', output, len(output))}" if output else ".")
        )
    return "\n".join(lines)
