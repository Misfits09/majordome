"""What a person sends over a session's socket is acted on, or refused out loud."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from api.main import app
from api.models import FILES_ONLY_MESSAGE
from api.services import accepted_turns
from fastapi.testclient import TestClient

from specifications.interfaces.events import EventType, SessionEvent
from tests.integration.test_websocket_replay import (
    HEADERS,
    _await_turn_completion,
    _read_type,
    _wire_app,
)

SOCKET = "/v1/sessions/{}/ws?token="


def _socket(client: TestClient, session_id: str) -> Any:
    return client.websocket_connect(f"/v1/sessions/{session_id}/ws", headers=HEADERS)


def _asked(session_id: str) -> list[str]:
    record = app.state.session_store._sessions[session_id]
    return [m.content for m in record.conversation_history if m.role == "user"]


def test_a_decision_nothing_waits_for_is_refused_out_loud() -> None:
    _wire_app("session_late_decision")
    client = TestClient(app)
    with _socket(client, "session_late_decision") as ws:
        ws.send_json({"type": "approval", "action_id": "ap_gone", "approved": True})
        approval = _read_type(ws, "error")
        ws.send_json({"type": "answer_question", "question_id": "q_gone", "selected_options": []})
        question = _read_type(ws, "error")

    assert (approval["code"], approval["action_id"], approval["retry"]) == (
        "approval_unanswered",
        "ap_gone",
        False,
    )
    assert "no longer waiting" in approval["detail"]
    assert (question["code"], question["question_id"]) == ("question_unanswered", "q_gone")


def _published(session_id: str, kind: EventType, payload: dict[str, Any]) -> None:
    event = SessionEvent(session_id=session_id, event_type=kind, payload=payload)
    asyncio.run(app.state.event_bus.publish(event))


@pytest.mark.parametrize("decided", [False, True], ids=["still waiting", "decided elsewhere"])
def test_only_a_request_the_turn_still_waits_on_is_offered_again(decided: bool) -> None:
    session_id = f"session_two_tabs_{decided}"
    _wire_app(session_id)
    app.state.session_store._sessions[session_id].is_processing = True
    request = {
        "action_id": "ap_two_tabs",
        "action_type": "command",
        "command_or_path": "make deploy",
        "risk_level": "high",
    }
    _published(session_id, EventType.APPROVAL_REQUIRED, request)
    _published(session_id, EventType.STATUS_CHANGED, {"state": "paused_for_input"})
    if decided:  # the other tab's approval: the turn goes on
        _published(session_id, EventType.STATUS_CHANGED, {"state": "running"})

    with _socket(TestClient(app), session_id) as ws:
        ws.send_json({"type": "approval", "action_id": "ap_two_tabs", "approved": True})
        refused = _read_type(ws, "error")

    assert refused["retry"] is not decided
    assert ("no longer waiting" in refused["detail"]) is decided
    assert "nothing was run" not in refused["detail"]


def test_a_message_the_server_failed_to_take_is_reported_and_can_be_sent_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session_id = "session_failing_store"
    _wire_app(session_id)
    real = accepted_turns.insert_row
    failures = [ConnectionError("database is gone")]

    async def flaky(*args: Any) -> Any:
        if failures:
            raise failures.pop()
        return await real(*args)

    monkeypatch.setattr(accepted_turns, "insert_row", flaky)
    client = TestClient(app)
    turn = {"type": "turn", "content": "Ship it", "message_id": "msg-retry-1"}
    with _socket(client, session_id) as ws:
        ws.send_json(turn)
        refused = _read_type(ws, "error")
        ws.send_json(turn)  # the socket stayed open
        assert _read_type(ws, "ack")["message_id"] == "msg-retry-1"
        _await_turn_completion(client, session_id)
        ws.send_json(turn)  # sent once more, as after a lost acknowledgement
        again = _read_type(ws, "ack", limit=200)
        assert (again["message_id"], again["known"]) == ("msg-retry-1", True)

    assert (refused["code"], refused["message_id"]) == ("not_handled", "msg-retry-1")
    assert _asked(session_id) == ["Ship it"]


def test_a_turn_posted_twice_under_one_message_id_runs_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session_id = "session_posted_twice"
    _wire_app(session_id)
    with TestClient(app) as client:
        _wire_app(session_id)  # the lifespan installed its own services
        monkeypatch.setattr(app.state, "db_manager", None)  # the session is in memory
        body = {"prompt": "Ship it", "message_id": "msg-posted-1"}
        url = f"/v1/sessions/{session_id}/turns"
        first = client.post(url, json=body, headers=HEADERS).json()
        _await_turn_completion(client, session_id)
        again = client.post(url, json=body, headers=HEADERS).json()

    assert (first["status"], first["message_id"]) == ("started", "msg-posted-1")
    assert again["status"] == "duplicate"
    assert _asked(session_id) == ["Ship it"]


def test_a_message_made_only_of_files_starts_a_turn_and_an_empty_one_is_refused() -> None:
    session_id = "session_files_only"
    _wire_app(session_id)
    client = TestClient(app)
    with _socket(client, session_id) as ws:
        ws.send_json({"type": "turn", "content": "  ", "message_id": "msg-empty"})
        refused = _read_type(ws, "error")
        ws.send_json({"type": "turn", "content": "", "attachment_ids": ["att_1"]})
        _await_turn_completion(client, session_id)

    assert (refused["message_id"], refused["frame"]) == ("msg-empty", "turn")
    assert _asked(session_id) == [FILES_ONLY_MESSAGE]
