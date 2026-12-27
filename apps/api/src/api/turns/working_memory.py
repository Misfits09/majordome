"""What a turn is told about its session's plan, and when the workspace copy can be trusted."""

import logging
from typing import Any

from agent_core.checklist import checklist_note

from specifications.interfaces.sandbox import SandboxStatus
from specifications.interfaces.session import SessionRecord

logger = logging.getLogger(__name__)

# The same bound the engine puts on a working-memory file it reads from the sandbox.
_FILE_CHARS = 12_000
_FILES = (("plan_md", "Working Plan", "PLAN.md"), ("progress_md", "Progress", "PROGRESS.md"))


async def sandbox_running(driver: Any, session_id: str) -> bool:
    """Whether the workspace can be read now; a driver that cannot say is taken to be running."""
    if not hasattr(driver, "get_status"):
        return True
    try:
        return bool(await driver.get_status(session_id) == SandboxStatus.RUNNING)
    except Exception:
        logger.debug("Sandbox status of %s is unknown", session_id, exc_info=True)
        return False


async def session_plan_note(session: SessionRecord, driver: Any) -> str:
    """The checklist, and the agent's own plan files when no running sandbox can be read.

    The engine reads the files from a running sandbox itself; a stopped one is not started for
    them, so the copy kept with the session stands in.
    """
    sections = [checklist_note(session.checklist)]
    if driver is not None and not await sandbox_running(driver, session.session_id):
        meta = session.metadata if isinstance(session.metadata, dict) else {}
        for key, title, name in _FILES:
            if text := str(meta.get(key) or "").strip():
                sections.append(f"{title} (.majordome/{name}):\n{text[:_FILE_CHARS]}")
    return "\n\n".join(section for section in sections if section)
