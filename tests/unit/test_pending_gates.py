"""A tab that connects while a turn waits on a person still gets the card."""

from __future__ import annotations

import asyncio
import time

import pytest
from api.main import app
from api.services.pending_gates import pending_gates
from fastapi.testclient import TestClient

from specifications.interfaces.events import EventType, SessionEvent


def _event(kind: EventType, **payload: object) -> SessionEvent:
    return SessionEvent(session_id="s", event_type=kind, payload=dict(payload))


APPROVAL = _event(
    EventType.APPROVAL_REQUIRED,
    action_id="ap_1",
    action_type="bash_exec",
    command_or_path="bash_exec: make",
    risk_level="medium",
    policy_decision="require_human",
)


def test_an_unanswered_approval_is_pending() -> None:
    gates = pending_gates([_event(EventType.LOG_CHUNK, text="x"), APPROVAL])
    assert gates.approval is not None and gates.approval["action_id"] == "ap_1"
    assert gates.decision is None


def test_it_stays_pending_while_other_tools_keep_producing_output() -> None:
    gates = pending_gates([APPROVAL, _event(EventType.LOG_CHUNK, text="parallel tool output")])
    assert gates.approval is not None


@pytest.mark.parametrize(
    "resolution",
    [
        _event(EventType.STATUS_CHANGED, state="running"),
        _event(EventType.STATUS_CHANGED, status="completed"),
        _event(EventType.STATUS_CHANGED, status="cancelled"),
        _event(EventType.STATUS_CHANGED, status="error"),
    ],
)
def test_resuming_or_ending_the_turn_clears_it(resolution: SessionEvent) -> None:
    assert pending_gates([APPROVAL, resolution]).approval is None


def test_an_approval_the_policy_already_decided_never_waits_for_a_person() -> None:
    decided = _event(EventType.APPROVAL_REQUIRED, action_id="ap_2", policy_decision="auto_approve")
    assert pending_gates([decided]).approval is None


def test_a_question_is_pending_until_it_is_answered() -> None:
    question = _event(EventType.DECISION_REQUIRED, question_id="q1", question="Which?")
    assert pending_gates([question]).decision is not None
    answered = _event(EventType.DECISION_SUBMITTED, question_id="q1")
    assert pending_gates([question, answered]).decision is None


def test_a_gate_is_settled_by_its_own_answer_alone() -> None:
    other = _event(EventType.APPROVAL_REQUIRED, action_id="ap_2", policy_decision="require_human")
    question = _event(EventType.DECISION_REQUIRED, question_id="q1")
    asked = [APPROVAL, question, other]
    for settled in (
        _event(EventType.APPROVAL_DECIDED, action_id="ap_1", approved=True),
        _event(EventType.PLAN_DECIDED, action_id="ap_1", approved=True),
        _event(EventType.STATUS_CHANGED, state="running", action_id="ap_1"),
    ):
        gates = pending_gates([*asked, settled])
        assert [g["action_id"] for g in gates.approvals] == ["ap_2"]
        assert gates.decision is not None


def test_a_newer_turn_abandons_older_gates() -> None:
    new_turn = _event(
        EventType.STATUS_CHANGED, status="running", message="Analyzing instruction..."
    )
    assert pending_gates([APPROVAL, new_turn]).approval is None


HEADERS = {
    "X-Tenant-Org-Id": "test_org",
    "X-Tenant-User-Id": "gate_user",
    "X-User-Role": "developer",
}


def test_the_websocket_sync_frame_carries_the_pending_gate() -> None:
    with TestClient(app) as client:
        app.state.db_manager = None
        created = client.post("/v1/sessions", json={"title": "gated"}, headers=HEADERS).json()
        session_id = created["session_id"]
        asyncio.run(
            app.state.event_bus.publish(
                SessionEvent(
                    session_id=session_id,
                    event_type=EventType.APPROVAL_REQUIRED,
                    payload={
                        "action_id": "ap_late",
                        "action_type": "bash_exec",
                        "command_or_path": "bash_exec: make",
                        "risk_level": "medium",
                        "policy_decision": "require_human",
                    },
                )
            )
        )
        with client.websocket_connect(f"/v1/sessions/{session_id}/ws", headers=HEADERS) as ws:
            sync = ws.receive_json()

    assert sync["type"] == "sync"
    assert sync["pending_approval"]["action_id"] == "ap_late"
    assert sync["pending_decision"] is None


def test_an_approval_nobody_answered_is_still_shown_long_after_its_page_was_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def publish(session_id: str, kind: EventType, **payload: object) -> None:
        event = SessionEvent(session_id=session_id, event_type=kind, payload=dict(payload))
        asyncio.run(app.state.event_bus.publish(event))

    with TestClient(app) as client:
        app.state.db_manager = None
        histories = app.state.event_bus._history
        late = 0.0
        monkeypatch.setattr(histories, "_clock", lambda: time.monotonic() + late)
        created = client.post("/v1/sessions", json={"title": "gated"}, headers=HEADERS).json()
        session_id, path = created["session_id"], f"/v1/sessions/{created['session_id']}/ws"
        publish(session_id, EventType.TOKEN, delta="x" * 1000)
        publish(session_id, EventType.APPROVAL_REQUIRED, **APPROVAL.payload)
        for _ in range(3):
            late += 3600
            publish("another", EventType.TOKEN, delta="x")
        with client.websocket_connect(path, headers=HEADERS) as ws:
            assert ws.receive_json()["pending_approval"] == APPROVAL.payload
        assert histories.since(session_id, 0)[0].event_type is EventType.APPROVAL_REQUIRED

        # Answered: the session is forgotten like any other.
        publish(session_id, EventType.STATUS_CHANGED, status="running", state="running")
        late += 3600
        publish("another", EventType.TOKEN, delta="x")
        assert session_id not in histories
