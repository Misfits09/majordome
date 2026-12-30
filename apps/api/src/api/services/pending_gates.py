"""Which human gates a session is still waiting on, derived from its event history.

A person may open (or reload) a session while its turn is paused for approval. The approval
request was published once, before they connected, so without help the card never appears and
the turn waits forever. The bus history is the one record every replica shares, so the pending
gate is recovered from it rather than from a replica's in-memory state.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

from specifications.interfaces.events import EventType, SessionEvent

# Status payloads that mean the turn is no longer paused on a person.
_RESUMED_STATES = frozenset({"running"})
_TURN_OVER = frozenset({"completed", "error", "cancelled"})


@dataclass(frozen=True)
class PendingGates:
    approval: dict[str, Any] | None = None
    decision: dict[str, Any] | None = None


def asks_a_person(event: SessionEvent) -> bool:
    if event.event_type is EventType.APPROVAL_REQUIRED:
        # A policy that decided on the organization's behalf never waits for a person.
        return bool(event.payload.get("policy_decision", "require_human") == "require_human")
    return event.event_type is EventType.DECISION_REQUIRED


def open_requests(events: Iterable[SessionEvent]) -> list[SessionEvent]:
    """The approval requests and questions among ``events`` that nothing after them settled."""
    waiting: list[SessionEvent] = []
    for event in events:
        kind, payload = event.event_type, event.payload
        if asks_a_person(event):
            waiting.append(event)
        elif kind is EventType.DECISION_SUBMITTED:
            waiting = [one for one in waiting if one.event_type is not EventType.DECISION_REQUIRED]
        elif kind is EventType.STATUS_CHANGED and (
            payload.get("state") in _RESUMED_STATES
            or payload.get("status") in _TURN_OVER
            or payload.get("status") == "running"  # a new turn: older gates were abandoned
        ):
            waiting = []
    return waiting


def pending_gates(events: Iterable[SessionEvent]) -> PendingGates:
    approval: dict[str, Any] | None = None
    decision: dict[str, Any] | None = None
    for event in open_requests(events):
        if event.event_type is EventType.APPROVAL_REQUIRED:
            approval = dict(event.payload)
        else:
            decision = dict(event.payload)
    return PendingGates(approval=approval, decision=decision)
