"""Resume turns that a restart interrupted.

A deploy, a node drain or a crash used to end a running task with an ``interrupted`` marker and
leave the user to notice and re-send. The conversation (including finished tool results) is
durable, and the sandbox outlives the API process, so the task can simply continue: the
replica that finds the interrupted turn claims it atomically and runs one more turn that tells
the agent what happened.

Bounded on purpose: a task is resumed at most ``MAJORDOME_TURN_AUTO_RESUME_ATTEMPTS`` times
(a turn that keeps killing its process stops looping), only soon after the interruption, never
when the user has since written something else, and never when the organization has turned
``governance.auto_resume_turns`` off.
"""

from __future__ import annotations

import logging
import os
import time
from collections.abc import Awaitable, Callable

from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from api.db.models import SessionQueuedMessageModel
from api.db.session import DatabaseSessionManager
from api.db.store import (
    TURN_STATUS_INTERRUPTED,
    ResumableTurn,
    TurnTraceRecord,
    TurnTraceStore,
)
from api.services.settings import load_org_config
from api.services.turn_trace import INTERRUPTED_TURN_ERROR, PROCESS_INSTANCE_ID

logger = logging.getLogger(__name__)

DEFAULT_AUTO_RESUME_ATTEMPTS = 2
# Past this the user has probably moved on and the workspace may have been reaped.
RESUME_WINDOW_SECONDS = 15 * 60

RESUME_NOTICE = (
    "The server running your previous work restarted before it finished. The conversation and "
    "the workspace are as you left them. Review what you already did (a tool that was running "
    "has no result), then continue the original task without repeating work that succeeded."
)

ResumeTurn = Callable[[ResumableTurn], Awaitable[None]]


def auto_resume_attempts() -> int:
    raw = os.getenv("MAJORDOME_TURN_AUTO_RESUME_ATTEMPTS", "").strip()
    return int(raw) if raw.isdigit() else DEFAULT_AUTO_RESUME_ATTEMPTS


async def _org_allows_resume(db_manager: DatabaseSessionManager, org_id: str) -> bool:
    settings, _ = await load_org_config(db_manager, org_id, "governance")
    return bool(settings.get("auto_resume_turns", True))


def resume_id(trace_id: str) -> str:
    """The record of the turn that carries an interrupted one on: one per interruption."""
    return f"resume:{trace_id}"[:64]


async def awaiting_resume(
    db_manager: DatabaseSessionManager | None, org_id: str, session_id: str
) -> bool:
    """Whether the session's last turn is waiting to be resumed after a restart.

    A message sent now belongs to that work: the resumed turn takes it (``resume_claimed_turn``),
    so it is held instead of starting a turn that would take the resume's place.
    """
    attempts = auto_resume_attempts()
    if db_manager is None or attempts < 1:
        return False
    try:
        return await _org_allows_resume(db_manager, org_id) and await TurnTraceStore(
            db_manager
        ).awaiting_resume(
            session_id,
            org_id,
            max_attempts=attempts,
            interrupted_after=int(time.time()) - RESUME_WINDOW_SECONDS,
            error=INTERRUPTED_TURN_ERROR,
        )
    except Exception:
        logger.exception("Could not tell whether %s awaits a resume", session_id)
        return False


async def turn_to_resume(
    db_manager: DatabaseSessionManager | None, org_id: str, session_id: str
) -> TurnTraceRecord | None:
    """The interrupted turn the platform is about to carry on, for a page opened meanwhile."""
    if db_manager is None or not await awaiting_resume(db_manager, org_id, session_id):
        return None
    return await TurnTraceStore(db_manager).running_turn(
        session_id, org_id, TURN_STATUS_INTERRUPTED
    )


async def resume_interrupted_turns(
    admin_manager: DatabaseSessionManager | None,
    app_manager: DatabaseSessionManager | None,
    resume: ResumeTurn,
) -> int:
    """Claim interrupted turns and hand each to ``resume``; returns how many were resumed.

    ``admin_manager`` (the schema owner) sees every tenant's rows to make the claim;
    ``app_manager`` reads each organization's settings under its own tenant context.
    """
    attempts = auto_resume_attempts()
    if admin_manager is None or attempts < 1:
        return 0

    async def record(session: AsyncSession, turn: ResumableTurn) -> None:
        # The organization and limits are read, and the instruction written, as it starts.
        session.add(
            SessionQueuedMessageModel(
                id=resume_id(turn.trace_id),
                session_id=turn.session_id,
                org_id=turn.org_id,
                content=RESUME_NOTICE,
                delivery="turn",
                status="accepted",
                request={
                    "synthetic": True,
                    "resumes": turn.trace_id,
                    "resume_attempt": turn.resume_attempt + 1,
                },
                owner_instance=PROCESS_INSTANCE_ID,
                owner_seen_at=int(time.time()),
            )
        )

    claimed = await TurnTraceStore(admin_manager).claim_resumable(
        PROCESS_INSTANCE_ID,
        max_attempts=attempts,
        interrupted_after=int(time.time()) - RESUME_WINDOW_SECONDS,
        error=INTERRUPTED_TURN_ERROR,
        record=record,
    )
    resumed = 0
    for turn in claimed:
        if app_manager is not None and not await _org_allows_resume(app_manager, turn.org_id):
            logger.info(
                "Organization %s disabled auto-resume; leaving %s interrupted",
                turn.org_id,
                turn.trace_id,
            )
            async with admin_manager.session() as session:
                await session.execute(
                    update(SessionQueuedMessageModel)
                    .where(SessionQueuedMessageModel.id == resume_id(turn.trace_id))
                    .values(status="cancelled")
                )
            continue
        try:
            await resume(turn)
            resumed += 1
        except Exception:
            logger.exception("Could not resume interrupted turn %s", turn.trace_id)
    if resumed:
        logger.warning("Resumed %d interrupted turn(s)", resumed)
    return resumed
