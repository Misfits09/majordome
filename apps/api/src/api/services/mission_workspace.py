"""What the platform does in a run's sandbox inside its turn, under the session's lock, before
the model reads anything: bring the branch up to date with what was pushed to it, keep in a file
an input the prompt had to cut, and run the mission's pre-checks (``mission_pre_checks``).
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable

from fastapi import FastAPI
from sandbox_driver.workspace import RepositoryNotFoundError, resolve_repository_dir

from api.services.mission_pre_checks import PreCheckStep, pre_check_step
from api.services.outside_text import is_cut, titled
from api.services.session_support import active_repository_of
from specifications.interfaces.automation import OWN_SOURCES, Mission, TriggerEvent
from specifications.interfaces.sandbox import SandboxDriverProtocol, SandboxStatus
from specifications.interfaces.session import SessionRecord

logger = logging.getLogger(__name__)

SYNC_TIMEOUT_SECONDS = 120
# The branch that is checked out, moved forward to what its own upstream has and nothing else: a
# rebase (on the default branch, or after a force push) rewrites what the agent already published.
_SYNC = "git fetch origin && git merge --ff-only '@{upstream}'"


async def sync_active_repository(
    driver: SandboxDriverProtocol | None, session: SessionRecord
) -> None:
    """Bring a running session's active repository up to date before a follow-up, best effort.
    A stopped sandbox is left alone: it starts when the turn needs it, and the agent fetches."""
    if driver is None or await driver.get_status(session.session_id) != SandboxStatus.RUNNING:
        return
    try:
        folder = await resolve_repository_dir(
            driver, session.session_id, active=active_repository_of(session)
        )
    except RepositoryNotFoundError:
        return
    await driver.exec_command(
        session.session_id, _SYNC, workdir=folder, timeout_seconds=SYNC_TIMEOUT_SECONDS
    )


def input_path(run_id: str) -> str:
    """Outside every repository, so that it is never committed."""
    return f"/workspace/run-input-{run_id}.txt"


def _cut_input(event: TriggerEvent) -> str:
    """The input the prompt had to cut, whole; empty when it cut nothing. A call of the mission
    quotes its body, a forge's or tracker's event its title with it (``mission_runs._task``)."""
    text = event.body if event.source in OWN_SOURCES else titled(event.title, event.body)
    return text if is_cut(text) else ""


def run_step(
    app: FastAPI, mission: Mission, event: TriggerEvent, run_id: str, *, follow_up: bool
) -> PreCheckStep | None:
    """The run's workspace step, or ``None`` when it has nothing to prepare."""
    checks = pre_check_step(app, mission, event, run_id)
    whole = _cut_input(event)
    if checks is None and not whole and not follow_up:
        return None

    async def step(
        driver: SandboxDriverProtocol,
        ensure_sandbox: Callable[[str], Awaitable[None]],
        session_id: str,
    ) -> str:
        session = await app.state.session_store.get_session(session_id, include_history=False)
        if follow_up and session is not None:
            await sync_active_repository(driver, session)
        notes = []
        if whole:
            notes.append(await _keep_input(driver, ensure_sandbox, session_id, run_id, whole))
        if checks is not None:
            notes.append(await checks(driver, ensure_sandbox, session_id))
        return "\n\n".join(note for note in notes if note)

    return step


async def _keep_input(
    driver: SandboxDriverProtocol,
    ensure_sandbox: Callable[[str], Awaitable[None]],
    session_id: str,
    run_id: str,
    text: str,
) -> str:
    path = input_path(run_id)
    try:
        await ensure_sandbox(session_id)
        await driver.write_file(session_id, path, text)
    except Exception as err:  # the prompt already says how much of the input it left out
        logger.warning("The input of run %s could not be written to its workspace: %s", run_id, err)
        return ""
    return (
        f"The whole input ({len(text):,} characters) is in `{path}`: it is outside text too. "
        "Read it before you rely on what was cut."
    )
