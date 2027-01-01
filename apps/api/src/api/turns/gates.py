"""What a turn asks of a person: the answer to an approval, whatever it came through, and a
pending question kept with its turn (it survives a restart)."""

import logging
import time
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
from api.services.memory import remember_others_answer
from api.services.turn_trace import LEASE_TTL_SECONDS, TurnTraceAccumulator
from api.turns.limits import TurnLimits, last_limits
from specifications.interfaces.agent import (
    APPROVAL_RULE_SCOPES,
    PLAN_APPROVAL_ACTION,
    AnswerNotTakenError,
    TurnOverlay,
)
from specifications.interfaces.events import EventBusProtocol, EventType, SessionEvent
from specifications.interfaces.session import SessionStoreProtocol

logger = logging.getLogger(__name__)


class NotTheirsError(PermissionError):
    """An answer the running turn does not take from this person; says why."""


NOT_THEIR_APPROVAL = (
    "This runs or publishes as another member, so only they can approve it. "
    "You can still reject it."
)
NOT_THEIR_TURN = (
    "The running work uses another member's own runner or subscription, which takes only their "
    "answers. Send a message instead: it waits for a turn of its own."
)


async def require_their_yes(
    store: SessionStoreProtocol,
    org_id: str,
    session_id: str,
    asked: dict[str, Any] | None,
    decided_by: str,
) -> None:
    """Refuse a yes from anyone but the one member it takes, when the approval names one: their
    machine, plan or name would be used without them. ``asked`` is the approval as published;
    without it, the turn's own limits say whose yes any approval takes."""
    if asked is not None:
        approver = asked.get("approver_user_id")
    else:
        record = await store.get_session(session_id, org_id, include_history=False)
        limits = (last_limits(record) if record is not None else None) or TurnLimits(None, None)
        overlay = limits.overlay or TurnOverlay()
        approver = limits.sole or overlay.publish_as_user_id
    if approver not in (None, decided_by):
        raise NotTheirsError(NOT_THEIR_APPROVAL)


async def require_their_turn(
    store: SessionStoreProtocol, org_id: str, session_id: str, person: str
) -> None:
    """Refuse words for a running turn that takes one member's only, when not ``person``'s."""
    record = await store.get_session(session_id, org_id, include_history=False)
    running = last_limits(record) if record is not None and record.is_processing else None
    if running is not None and running.sole not in (None, person):
        raise NotTheirsError(NOT_THEIR_TURN)


async def answer_approval(
    *,
    orchestrator: Any,
    session_store: SessionStoreProtocol,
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
    it and ``NotTheirsError`` when the yes is not this person's to give; returns the rule
    saved when the person asked to remember a yes.
    """
    # Read before the turn resumes: what was decided is what the person was shown.
    asked = published_approval(event_bus, session_id, action_id)
    if approved and event_bus and (asked or {}).get("action_type") == PLAN_APPROVAL_ACTION:
        from api.services.plan_approval import approve_by_button

        record = await session_store.get_session(session_id, org_id, include_history=False)
        if record is None:
            raise KeyError(f"Session {session_id} does not exist")
        await approve_by_button(
            orchestrator=orchestrator,
            store=session_store,
            event_bus=event_bus,
            db_mgr=db_mgr,
            record=record,
            action_id=action_id,
            decided_by=decided_by,
        )
        return None
    if approved:
        await require_their_yes(session_store, org_id, session_id, asked, decided_by)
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


async def answer_question(
    state: Any,
    org_id: str,
    session_id: str,
    question_id: str,
    options: Sequence[str],
    text: str | None,
    answered_by: str,
) -> None:
    """Answer the agent's question from the web app or the API: the waiting turn goes on with it,
    else a new one carries on from the question's stored copy.

    Raises ``KeyError`` when nothing waits for it, ``NotTheirsError`` when the turn does not
    take this person's words and ``AnswerNotTakenError`` when the turn that asked could not be
    reached.
    """
    await require_their_turn(state.session_store, org_id, session_id, answered_by)
    record = await state.session_store.get_session(session_id, org_id, include_history=False)
    by_other = record is not None and record.tenant_user_id != answered_by
    if by_other:  # before the turn has the answer, which may be on another replica
        await remember_others_answer(state.session_store, session_id, org_id, answered_by)
    try:
        await state.orchestrator.submit_question_answer(
            session_id=session_id,
            question_id=question_id,
            selected_options=options,
            custom_text=text,
            by_other=by_other,
        )
    except KeyError:
        if not await continue_from_stored_question(
            state, org_id, session_id, question_id, options, text, answered_by
        ):
            raise
        return
    await publish_question_answer(state.event_bus, session_id, question_id, options, text)
    await _forget_pending_decisions(getattr(state, "db_manager", None), session_id, org_id)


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
    # Announced once the turn that has it is stored: no server that stops now loses the answer.
    await start_turn(
        state,
        session_id,
        decision_answer_prompt(str(stored.get("question_text") or "your question"), options, text),
        author_user_id=answered_by,
        synthetic_prompt=True,
    )
    await publish_question_answer(state.event_bus, session_id, question_id, options, text)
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
    While that turn's lease still holds, ``AnswerNotTakenError``.
    """
    if db_mgr is None:
        return None
    try:
        return await TurnTraceStore(db_mgr).take_pending_decision(
            session_id, org_id, question_id, alive_since=int(time.time()) - LEASE_TTL_SECONDS
        )
    except AnswerNotTakenError:
        raise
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
