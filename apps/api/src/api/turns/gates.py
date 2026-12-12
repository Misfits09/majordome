"""What a turn asks of a person: the answer to an approval, whatever it came through, and a
pending question kept with its turn (it survives a restart)."""

import logging
from collections.abc import Sequence
from typing import Any

from api.db.session import DatabaseSessionManager
from api.db.store import TurnTraceStore
from api.services.approval_rules import (
    StoredRule,
    published_approval,
    remember_answered_approval,
)
from api.services.audit import AuditService
from api.services.decision_answer import decision_answer_prompt
from api.services.turn_trace import TurnTraceAccumulator
from specifications.interfaces.agent import APPROVAL_RULE_SCOPES
from specifications.interfaces.events import EventBusProtocol, EventType, SessionEvent

logger = logging.getLogger(__name__)


async def answer_approval(
    *,
    orchestrator: Any,
    event_bus: EventBusProtocol | None,
    db_mgr: DatabaseSessionManager | None,
    org_id: str,
    session_id: str,
    action_id: str,
    approved: bool,
    decided_by: str,
    remember: str | None = None,
) -> StoredRule | None:
    """Give the waiting turn a person's yes or no, and record who decided.

    The one way in for the cockpit, the API, Slack and the chat platforms, so that none of them
    can leave the audit trail without the decision. Raises ``KeyError`` when nothing waits for
    it; returns the rule saved when the person asked to remember a yes.
    """
    # Read before the turn resumes: what was decided is what the person was shown.
    asked = published_approval(event_bus, session_id, action_id)
    await orchestrator.submit_human_approval(
        session_id=session_id, action_id=action_id, approved=approved
    )
    await AuditService(db_mgr).record_approval_decision(
        org_id=org_id,
        actor_user_id=decided_by,
        session_id=session_id,
        action_type=(asked or {}).get("action_type"),
        risk_level=(asked or {}).get("risk_level"),
        approved=approved,
        approved_by=decided_by,
    )
    if not approved or remember not in APPROVAL_RULE_SCOPES:
        return None
    return await remember_answered_approval(
        db_mgr=db_mgr,
        event_bus=event_bus,
        payload=asked,
        scope=str(remember),
        org_id=org_id,
        session_id=session_id,
        user_id=decided_by,
    )


async def publish_question_answer(
    event_bus: EventBusProtocol,
    session_id: str,
    question_id: str,
    options: Sequence[str],
    text: str | None,
) -> None:
    await event_bus.publish(
        SessionEvent(
            session_id=session_id,
            event_type=EventType.DECISION_SUBMITTED,
            payload={
                "question_id": question_id,
                "selected_options": list(options),
                "custom_text": text,
            },
        )
    )


async def continue_from_stored_question(
    state: Any,
    org_id: str,
    session_id: str,
    question_id: str,
    options: Sequence[str],
    text: str | None,
    answered_by: str,
) -> bool:
    """Answer a question whose turn ended with its server, by starting the turn that carries on
    with the answer; whether the question was still there to answer."""
    from api.turns.tasks import start_turn

    stored = await take_stored_question(
        getattr(state, "db_manager", None), session_id, org_id, question_id
    )
    if stored is None:
        return False
    await publish_question_answer(state.event_bus, session_id, question_id, options, text)
    start_turn(
        state,
        session_id,
        decision_answer_prompt(str(stored.get("question_text") or "your question"), options, text),
        author_user_id=answered_by,
        synthetic_prompt=True,
    )
    return True


async def _remember_pending_decision(
    db_mgr: DatabaseSessionManager, trace: TurnTraceAccumulator, decision: dict[str, Any]
) -> None:
    """Keep the question with the turn so a restart cannot lose it. Never fails the turn."""
    try:
        await TurnTraceStore(db_mgr).set_pending_decision(trace.trace_id, trace.org_id, decision)
    except Exception as err:
        logger.warning("Could not persist the pending question of %s: %s", trace.trace_id, err)


async def take_stored_question(
    db_mgr: DatabaseSessionManager | None, session_id: str, org_id: str, question_id: str
) -> dict[str, Any] | None:
    """The stored question, if it is the one still pending, cleared so it is answered once.

    The turn that asked it died with its server; answering it starts a continuation instead.
    """
    if db_mgr is None:
        return None
    try:
        return await TurnTraceStore(db_mgr).take_pending_decision(session_id, org_id, question_id)
    except Exception as err:
        logger.warning("Could not take stored question %s: %s", question_id, err)
        return None


async def _forget_pending_decisions(
    db_mgr: DatabaseSessionManager | None, session_id: str, org_id: str
) -> None:
    """The question was answered or abandoned. Never fails the caller."""
    if db_mgr is None:
        return
    try:
        await TurnTraceStore(db_mgr).clear_pending_decisions(session_id, org_id)
    except Exception as err:
        logger.warning("Could not clear the stored question of %s: %s", session_id, err)
