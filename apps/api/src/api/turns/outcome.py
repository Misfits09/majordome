"""How a turn ended: decided once, and everything told or started afterwards follows from it.

The closing event, the outbound webhook, the turn's trace, the session's marker, the ticket's
comment, the next suggestion, the automatic continuation and a mission run's result each used to
work it out again from the turn's state, and disagreed: a stopped turn was reported as completed.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING

from api.db.store import (
    TURN_STATUS_CANCELLED,
    TURN_STATUS_COMPLETED,
    TURN_STATUS_ERROR,
    TURN_STATUS_INTERRUPTED,
)

if TYPE_CHECKING:
    from api.turns.context import TurnState


class Outcome(StrEnum):
    COMPLETED = "completed"
    # Ran out of the agent's step limit and answered with what it had.
    STEP_LIMIT = "step_limit"
    # Reached the turn's cost limit before it had an answer; its closing message says so.
    COST_LIMIT = "cost_limit"
    WAITING = "waiting"
    CANCELLED = "cancelled"
    FAILED = "failed"
    # Its server stops: the turn is carried on after the restart.
    INTERRUPTED = "interrupted"
    # Another replica carries the turn on: this one says and writes nothing more about it.
    SUPERSEDED = "superseded"


@dataclass(frozen=True)
class Ending:
    trace_status: str
    # The closing ``status_changed`` event; empty: none is sent.
    status: str = ""
    message: str = ""
    webhook: str = ""
    # The session's ``last_turn_status``.
    marker: str = ""
    # Whether the work reached an answer: a suggestion, a title, a summary may follow.
    answered: bool = False


ENDINGS = {
    Outcome.COMPLETED: Ending(
        TURN_STATUS_COMPLETED,
        "completed",
        "Agent turn complete.",
        "turn.completed",
        "completed",
        answered=True,
    ),
    Outcome.STEP_LIMIT: Ending(
        TURN_STATUS_COMPLETED,
        "completed",
        "Agent turn complete (step limit reached).",
        "turn.completed",
        "completed",
        answered=True,
    ),
    Outcome.COST_LIMIT: Ending(
        TURN_STATUS_COMPLETED,
        "completed",
        "The turn reached its cost limit.",
        "turn.failed",
        "cost_limit",
    ),
    Outcome.WAITING: Ending(
        TURN_STATUS_COMPLETED,
        "waiting",
        "Paused waiting for external condition.",
        "turn.completed",
        "waiting",
        answered=True,
    ),
    Outcome.CANCELLED: Ending(
        TURN_STATUS_CANCELLED, "cancelled", "Turn stopped.", "turn.cancelled", "cancelled"
    ),
    Outcome.FAILED: Ending(TURN_STATUS_ERROR, "error", "", "turn.failed", "error"),
    Outcome.INTERRUPTED: Ending(TURN_STATUS_INTERRUPTED),
    Outcome.SUPERSEDED: Ending(TURN_STATUS_INTERRUPTED),
}


def outcome_of_stream(state: TurnState, *, stopped: bool) -> Outcome:
    """What the agent's part of the turn came to. A person's Stop wins over everything else."""
    if stopped:
        return Outcome.CANCELLED
    if state.orchestrator_error:
        return Outcome.FAILED
    if state.is_waiting:
        return Outcome.WAITING
    if state.cost_limit_reached:
        return Outcome.COST_LIMIT
    return Outcome.STEP_LIMIT if state.had_post_failure_synthesis else Outcome.COMPLETED
