"""Asking a person in the middle of a turn: a question, an approval, the way out of a loop.

Each shows a card, marks the session as waiting, and parks the turn until someone answers, the
call is given up or the turn is stopped.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import asdict
from typing import Any

from agent_core.context import current_execution_ctx
from agent_core.decisions import gate_settled
from agent_core.interaction import DecisionGateManager
from agent_core.subagent_scope import gate_identity
from agent_core.tool_slot import human_wait
from agent_core.turn_run import OrchestratorState, SessionStates
from specifications.interfaces.agent import (
    APPROVAL_GRANTED_PREFIX,
    AgentEvent,
    ApprovalDetails,
    ApprovalRequest,
    InteractiveQuestion,
    TurnStopProtocol,
)

EventQueue = asyncio.Queue[AgentEvent | None]


def _asker() -> dict[str, str]:
    """Which child raised a gate, when a subagent did (the card names it)."""
    ctx = current_execution_ctx.get()
    return gate_identity(ctx.subagent if ctx is not None else None)


class HumanGates(DecisionGateManager):
    """The open gates of every session of this process, and how a turn waits at one."""

    def __init__(self, states: SessionStates) -> None:
        super().__init__()
        self._states = states
        # Wraps every wait on a human decision so the host can release scarce resources
        # (the process-wide turn slot) while the turn is parked.
        self.human_wait_scope: Callable[[], AbstractAsyncContextManager[None]] | None = None

    @asynccontextmanager
    async def parked(self) -> AsyncIterator[None]:
        """Wrap a wait for someone outside (a person, a run's caller), which may take hours: the
        waiting tool call keeps no concurrency permit and its clock stops (human_wait), and the
        host may release the process-wide turn slot."""
        async with human_wait():
            if self.human_wait_scope is None:
                yield
                return
            async with self.human_wait_scope():
                yield

    async def ask(
        self,
        session_id: str,
        queue: EventQueue,
        question: InteractiveQuestion,
        *,
        asker: dict[str, str] | None = None,
        announce_pause: bool = True,
    ) -> tuple[list[str], str | None]:
        """Show ``question`` and wait for its answer (empty when the turn is stopped)."""
        question_id = question.question_id
        wait_event = asyncio.Event()
        self.register_question(question_id, session_id, wait_event, question)
        self._states[session_id] = OrchestratorState.PAUSED_FOR_INPUT.value
        await self._put(
            session_id, queue, "interactive_question", {**asdict(question), **(asker or {})}
        )
        if announce_pause:
            await self._announce_pause(session_id, queue, {"question_id": question_id})
        answered = False
        try:
            async with self.parked():
                await wait_event.wait()
            answered = True
        finally:
            answer = self.forget_question(question_id)
            ctx = current_execution_ctx.get()
            # Someone else's answer steers the turn: the owner's personal memory is off for it.
            if self.take_answered_by_other(question_id) and ctx is not None:
                ctx.others_spoke = True
            queue.put_nowait(gate_settled(session_id, question_id, answered))
        return answer

    async def answer_to(
        self,
        session_id: str,
        queue: EventQueue,
        stop: TurnStopProtocol | None,
        question: InteractiveQuestion,
    ) -> str:
        """The person's answer to the agent's own question, as the agent reads it."""
        reply = await self.reply_to(session_id, queue, stop, question)
        if reply is None:
            return "Execution was cancelled by the user."
        selected_options, custom_text = reply
        return f"User response: {', '.join(selected_options)}. Notes: {custom_text or 'None'}"

    async def reply_to(
        self,
        session_id: str,
        queue: EventQueue,
        stop: TurnStopProtocol | None,
        question: InteractiveQuestion,
    ) -> tuple[list[str], str | None] | None:
        """What the person chose and typed, or ``None`` when the turn was stopped first."""
        reply = await self.ask(session_id, queue, question, asker=_asker())
        if stop is not None and stop.stopped:
            return None
        await self._resume(session_id, queue, {"question_id": question.question_id})
        return reply

    async def approval_of(
        self,
        session_id: str,
        queue: EventQueue,
        stop: TurnStopProtocol | None,
        action_type: str,
        description: str,
        risk_level: str,
        details: ApprovalDetails | None = None,
    ) -> str:
        """Pause the turn until a human approves or denies a sensitive action."""
        action_id = f"ap_{uuid.uuid4().hex[:8]}"
        approval = ApprovalRequest(
            action_id=action_id,
            action_type=action_type,
            command_or_path=description,
            risk_level=risk_level,
            tool=details.tool if details else "",
            arguments=dict(details.arguments) if details else {},
            diff=details.diff if details else "",
            repository=details.repository if details else "",
        )
        wait_event = asyncio.Event()
        self.register_approval(action_id, session_id, wait_event, approval)
        self._states[session_id] = OrchestratorState.PAUSED_FOR_INPUT.value
        await self._put(session_id, queue, "approval_required", {**asdict(approval), **_asker()})
        await self._announce_pause(session_id, queue, {"action_id": action_id})
        answered = False
        try:
            async with self.parked():
                await wait_event.wait()
            answered = True
        finally:
            approved = self.forget_approval(action_id)
            queue.put_nowait(gate_settled(session_id, action_id, answered, approved=approved))

        if stop is not None and stop.stopped:
            return "Approval aborted: execution was cancelled by the user."
        await self._resume(session_id, queue, {"action_id": action_id})
        if approved:
            return f"{APPROVAL_GRANTED_PREFIX}: proceed with '{action_type}'."
        return (
            f"Denied by the user: do NOT perform '{action_type}'. "
            "Acknowledge the decision and continue with a safe alternative."
        )

    async def _announce_pause(
        self, session_id: str, queue: EventQueue, gate: dict[str, str]
    ) -> None:
        state = OrchestratorState.PAUSED_FOR_INPUT.value
        await self._put(session_id, queue, "status", {"state": state, **gate})

    async def _resume(self, session_id: str, queue: EventQueue, gate: dict[str, str]) -> None:
        state = OrchestratorState.RUNNING.value
        self._states[session_id] = state
        await self._put(session_id, queue, "status", {"state": state, **gate})

    @staticmethod
    async def _put(
        session_id: str, queue: EventQueue, event_type: str, payload: dict[str, Any]
    ) -> None:
        await queue.put(AgentEvent(event_type=event_type, session_id=session_id, payload=payload))
