"""What a turn is told about its session's plan, and when the workspace copy can be trusted."""

import logging
from typing import Any

from agent_core.checklist import checklist_note
from agent_core.context_parts import working_memory_parts
from agent_core.turn_context import CHECKLIST

from specifications.interfaces.sandbox import SandboxStatus
from specifications.interfaces.session import SessionRecord

logger = logging.getLogger(__name__)


async def sandbox_running(driver: Any, session_id: str) -> bool:
    """Whether the workspace can be read now; a driver that cannot say is taken to be running."""
    if not hasattr(driver, "get_status"):
        return True
    try:
        return bool(await driver.get_status(session_id) == SandboxStatus.RUNNING)
    except Exception:
        logger.debug("Sandbox status of %s is unknown", session_id, exc_info=True)
        return False


async def session_plan_parts(session: SessionRecord, driver: Any) -> dict[str, str]:
    """The checklist, and the agent's own plan files when no running sandbox can be read.

    The engine reads the files from a running sandbox itself; a stopped one is not started for
    them, so the copy kept with the session stands in. By the names of ``turn_context``'s parts.
    """
    parts = {CHECKLIST: checklist_note(session.checklist)}
    if driver is not None and not await sandbox_running(driver, session.session_id):
        meta = session.metadata if isinstance(session.metadata, dict) else {}
        parts |= working_memory_parts((meta.get("plan_md"), meta.get("progress_md")))
    return parts
