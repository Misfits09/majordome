"""Which human gates a session is still waiting on.

A person may open (or reload) a session while its turn is paused for an approval or a question.
The request was published once, before they connected, so without help the card never appears and
the turn waits forever. The session's record lists the gates its running turn waits on
(``turn_marks``), and what was published since it was read completes it; both are shared by every
replica. A turn that an older version runs has no such list: the event history is read instead.
Several gates can be open at once, since a step runs its calls in parallel.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import Any

from specifications.interfaces.events import EventBusProtocol, EventType, SessionEvent
from specifications.interfaces.session import SessionRecord, SessionStoreProtocol
from specifications.interfaces.turn_marks import latest_turn, open_gates

_TURN_OVER = frozenset({"completed", "error", "cancelled"})
_SETTLED_BY = {
    EventType.APPROVAL_DECIDED: "action_id",
    EventType.PLAN_DECIDED: "action_id",
    EventType.DECISION_SUBMITTED: "question_id",
}


@dataclass(frozen=True)
class PendingGates:
    """The open gates, oldest first, as they were published."""

    approvals: tuple[dict[str, Any], ...] = ()
    decisions: tuple[dict[str, Any], ...] = ()

    @property
    def approval(self) -> dict[str, Any] | None:
        return self.approvals[-1] if self.approvals else None

    @property
    def decision(self) -> dict[str, Any] | None:
        return self.decisions[-1] if self.decisions else None


def asks_a_person(event: SessionEvent) -> bool:
    if event.event_type is EventType.APPROVAL_REQUIRED:
        # A policy that decided on the organization's behalf never waits for a person.
        return bool(event.payload.get("policy_decision", "require_human") == "require_human")
    return event.event_type is EventType.DECISION_REQUIRED


def _gate_id(event: SessionEvent) -> str:
    return str(event.payload.get("action_id") or event.payload.get("question_id") or "")


class _Gates:
    def __init__(self) -> None:
        self.open: dict[str, tuple[str, dict[str, Any]]] = {}

    def apply(self, event: SessionEvent) -> bool:
        """Whether the event opened or settled a gate."""
        kind, payload = event.event_type, event.payload
        if kind is EventType.APPROVAL_REQUIRED:
            if asks_a_person(event):
                self.open[str(payload.get("action_id") or "")] = ("approval", dict(payload))
        elif kind is EventType.DECISION_REQUIRED:
            self.open[str(payload.get("question_id") or "")] = ("question", dict(payload))
        elif kind in _SETTLED_BY:
            self.open.pop(str(payload.get(_SETTLED_BY[kind]) or ""), None)
        else:
            return False
        return True

    def pending(self) -> PendingGates:
        shown = list(self.open.values())
        return PendingGates(
            approvals=tuple(p for kind, p in shown if kind == "approval"),
            decisions=tuple(p for kind, p in shown if kind == "question"),
        )


def _open_after(events: Iterable[SessionEvent]) -> _Gates:
    gates = _Gates()
    for event in events:
        if gates.apply(event) or event.event_type is not EventType.STATUS_CHANGED:
            continue
        payload = event.payload
        resumed = _gate_id(event)
        if payload.get("state") == "running" and resumed:
            gates.open.pop(resumed, None)  # this gate was answered; another may still wait
        elif (
            "running" in (payload.get("state"), payload.get("status"))
            or payload.get("status") in _TURN_OVER
        ):
            gates.open.clear()  # the turn went on or ended, or a new one abandoned them
    return gates


def pending_gates(events: Iterable[SessionEvent]) -> PendingGates:
    """The open gates by the session's whole event history."""
    return _open_after(events).pending()


def open_requests(events: Sequence[SessionEvent]) -> list[SessionEvent]:
    """The approval requests and questions among ``events`` that nothing after them settled."""
    waiting = _open_after(events).open
    return [event for event in events if asks_a_person(event) and _gate_id(event) in waiting]


def gates_of(record: SessionRecord, history: Sequence[SessionEvent], read_at: int) -> PendingGates:
    """The open gates by the session's record, read once ``read_at`` was the latest sequence, and
    the events held: what was published since, and the answers the turn has yet to note in it."""
    gates = _Gates()
    turn = latest_turn(record)
    if turn is not None and not turn.ended:
        gates.open = {
            gate_id: (str(gate.get("kind")), dict(gate.get("payload") or {}))
            for gate_id, gate in open_gates(record).items()
        }
    for event in history:
        if event.seq <= read_at:
            # An answer, or the request itself: whole, where the record's copy may be cut.
            if _gate_id(event) in gates.open:
                gates.apply(event)
            continue
        if gates.apply(event) or event.event_type is not EventType.STATUS_CHANGED:
            continue
        if event.payload.get("turn_start") or event.payload.get("final"):
            gates.open.clear()
    return gates.pending()


def keeps_gates(record: SessionRecord) -> bool:
    """Whether the record lists its turn's open gates (every turn since version 0.20)."""
    return latest_turn(record) is not None


async def read_pending_gates(
    store: SessionStoreProtocol, event_bus: EventBusProtocol, org_id: str, session_id: str
) -> PendingGates:
    """The session's open gates now, on any replica."""
    seq = event_bus.latest_seq(session_id)
    record = await store.get_session(session_id, org_id, include_history=False)
    history = event_bus.replay_since(session_id, 0)[0]
    if record is not None and keeps_gates(record):
        return gates_of(record, history, seq)
    return pending_gates(history)
