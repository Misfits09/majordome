"""What a turn is told about its session's plan, and when the workspace copy can be trusted."""

import logging
from collections.abc import Set
from typing import Any

from agent_core.checklist import checklist_note
from agent_core.context_parts import working_memory_parts
from agent_core.turn_context import CHECKLIST, PLAN, PROGRESS

from api.services.mission_records import review_base_of
from specifications.interfaces.sandbox import SandboxStatus
from specifications.interfaces.session import SessionRecord

logger = logging.getLogger(__name__)

# (session metadata key, turn-context part, workspace file)
_KEPT = (
    ("plan_md", PLAN, ".majordome/PLAN.md"),
    ("progress_md", PROGRESS, ".majordome/PROGRESS.md"),
)
# On a review's session: the copy is of files the reviewer wrote (``agent_core.plan_files``).
PLANS_CHECKED_KEY = "plans_checked"
NOT_RESTORED = (
    "This copy could not be written back to the workspace: write the file again before you "
    "rely on it or change it."
)


def drop_unchecked_plans(record: SessionRecord) -> None:
    """Forget the plan a review kept up to 0.20.0: it may be a file of the pull request."""
    known = record.metadata
    if review_base_of(known) is None or known.get(PLANS_CHECKED_KEY):
        return
    kept = {key for key, _, _ in _KEPT}
    record.metadata = {key: value for key, value in known.items() if key not in kept}


async def sandbox_running(driver: Any, session_id: str) -> bool:
    """Whether the workspace can be read now; a driver that cannot say is taken to be running."""
    if not hasattr(driver, "get_status"):
        return True
    try:
        return bool(await driver.get_status(session_id) == SandboxStatus.RUNNING)
    except Exception:
        logger.debug("Sandbox status of %s is unknown", session_id, exc_info=True)
        return False


async def restore_working_memory(driver: Any, session_id: str, metadata: Any) -> set[str]:
    """Write the kept plan and progress back where the workspace no longer has them.

    Returns the parts that could not be written, so that the caller keeps the copy and tells
    the agent.
    """
    lost: set[str] = set()
    if driver is None or not hasattr(driver, "write_file") or not isinstance(metadata, dict):
        return lost
    for key, part, path in _KEPT:
        if not (text := metadata.get(key)):
            continue
        try:
            await driver.write_file(session_id, path, str(text), overwrite=False)
        except FileExistsError:
            continue  # the workspace's own copy is the newer one
        except Exception:
            if await _readable(driver, session_id, path):
                continue
            logger.warning("Could not restore %s of session %s", path, session_id, exc_info=True)
            lost.add(part)
    return lost


async def _readable(driver: Any, session_id: str, path: str) -> bool:
    try:
        await driver.read_file(session_id, path)
    except Exception:
        return False
    return True


def kept_parts(session: SessionRecord, only: Set[str] | None = None) -> dict[str, str]:
    """The copy of the plan files kept with the session; ``only`` those that were not restored,
    said as such."""
    meta = session.metadata if isinstance(session.metadata, dict) else {}
    parts = working_memory_parts((meta.get("plan_md"), meta.get("progress_md")))
    if only is None:
        return parts
    return {name: f"{text}\n{NOT_RESTORED}" for name, text in parts.items() if name in only}


async def session_plan_parts(
    session: SessionRecord, driver: Any, unrestored: Set[str] = frozenset()
) -> dict[str, str]:
    """The checklist, and the agent's own plan files when they cannot be read from the workspace.

    The engine reads the files from a running sandbox itself; a stopped one is not started for
    them, so the copy kept with the session stands in. By the names of ``turn_context``'s parts.
    """
    parts = {CHECKLIST: checklist_note(session.checklist)}
    if driver is not None and not await sandbox_running(driver, session.session_id):
        parts |= kept_parts(session)
    else:
        parts |= kept_parts(session, unrestored)
    return parts
