"""The state of one turn of the platform's own loop, from its request to its answer."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from enum import Enum
from typing import Any

from agent_core.context import ExecutionContext
from agent_core.notes import reminder
from agent_core.progress import ProgressTracker
from specifications.interfaces.agent import NO_STEP_LIMIT, AgentEvent
from specifications.interfaces.llm import ChatMessage


class OrchestratorState(str, Enum):
    IDLE = "idle"
    RUNNING = "running"
    PLANNING = "planning"
    PAUSED_FOR_INPUT = "paused_for_input"
    WAITING = "waiting"
    COMPLETED = "completed"
    CANCELLED = "cancelled"
    ERROR = "error"


# The state of each session, kept by the orchestrator and set by what works on its turns.
SessionStates = dict[str, str]


@dataclass
class TurnRun:
    """Everything one ReAct turn needs between its phases."""

    session_id: str
    org_id: str
    conversation: list[ChatMessage]
    seed_messages: list[ChatMessage]
    react_model: str
    turn_limit: int
    event_queue: asyncio.Queue[AgentEvent | None]
    whitelisted_tools: list[str] | None
    exec_ctx: ExecutionContext
    verification_reminded: bool = False
    decision_reminded: bool = False
    draft_answer: str | None = None
    cumulative_cost_usd: float = 0.0
    continuations: int = 0
    # The parts of an answer the output limit cut, until the reply that ends it.
    answer_parts: list[str] = field(default_factory=list)
    step: int = 0
    last_compaction_step: int = -999
    # Where a provider refused a request as too large (0: none did), and the window it showed: the
    # rest of the turn keeps below it, so that it does not compact for a refusal at every step.
    refused_at: int = 0
    observed_window: int = 0
    # Engine instructions (see notes.py) to say with the next request, and those that hold for the
    # rest of the turn, which a compaction says again.
    next_notes: list[str] = field(default_factory=list)
    sticky_notes: list[str] = field(default_factory=list)
    progress_tracker: ProgressTracker = field(default_factory=ProgressTracker)
    # The state the turn started with, by part (see turn_context.py).
    context_parts: dict[str, str] = field(default_factory=dict)
    writing: asyncio.Lock = field(default_factory=asyncio.Lock)

    @property
    def number(self) -> int | None:
        """The turn's number in its session, which each message sent meanwhile moves on."""
        return self.exec_ctx.turn.index if self.exec_ctx.turn is not None else None

    @property
    def is_stopped(self) -> bool:
        stop = self.exec_ctx.callbacks.stop
        return stop is not None and stop.stopped

    def on_last_step(self) -> bool:
        return self.turn_limit != NO_STEP_LIMIT and self.step >= self.turn_limit - 1

    def stand(self, note: str) -> None:
        """Say ``note``, for the rest of the turn."""
        self.sticky_notes.append(note)
        self.next_notes.append(note)

    def say_notes(self) -> None:
        """Add what the platform has to say before the next request to the conversation."""
        notes, self.next_notes = self.next_notes, []
        if notes:
            self.conversation.append(reminder(notes, self.number))

    async def emit(self, event_type: str, payload: dict[str, Any]) -> None:
        await self.event_queue.put(
            AgentEvent(event_type=event_type, session_id=self.session_id, payload=payload)
        )

    async def show_reasoning(self, text: str) -> None:
        await self.emit("thought", {"delta": text, "is_reasoning": True})
        await asyncio.sleep(0)

    async def show_answer_text(self, text: str) -> None:
        """Stream a piece of the answer to the client (nothing for an empty or withheld piece).

        Never gives way: a Stop here would come before the conversation holds what was shown."""
        if text:
            await self.emit("thought", {"delta": text, "is_reasoning": False})
