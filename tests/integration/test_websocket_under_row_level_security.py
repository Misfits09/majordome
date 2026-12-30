"""WebSockets must see their sessions when PostgreSQL enforces row-level security.

The tenant middleware only covers HTTP requests, so a socket handler has to bind the caller's
organization itself; otherwise every session looks like "not found" and the cockpit never
streams. In-memory stores hide this, so the check needs PostgreSQL.
"""

from __future__ import annotations

import os
import time
import uuid

import pytest
from api.main import app
from fastapi.testclient import TestClient
from sqlalchemy import update
from starlette.websockets import WebSocketDisconnect

pytestmark = pytest.mark.skipif(not os.getenv("TEST_DATABASE_URL"), reason="needs PostgreSQL")

HEADERS = {
    "X-Tenant-Org-Id": "test_org",
    "X-Tenant-User-Id": "member_user",
    "X-User-Role": "developer",
}


def test_the_session_socket_serves_a_session_stored_behind_rls() -> None:
    with TestClient(app) as client:
        created = client.post(
            "/v1/sessions", json={"title": f"ws-{uuid.uuid4().hex[:6]}"}, headers=HEADERS
        )
        assert created.status_code == 200, created.text
        session_id = created.json()["session_id"]

        with client.websocket_connect(f"/v1/sessions/{session_id}/ws", headers=HEADERS) as ws:
            first = ws.receive_json()

    assert first["type"] == "sync" and first["session_id"] == session_id


def test_another_organizations_socket_still_cannot_see_it() -> None:
    other = {**HEADERS, "X-Tenant-Org-Id": "usage_org", "X-Tenant-User-Id": "usage_user"}
    with TestClient(app) as client:
        created = client.post("/v1/sessions", json={"title": "mine"}, headers=HEADERS)
        session_id = created.json()["session_id"]

        with pytest.raises(WebSocketDisconnect):
            with client.websocket_connect(f"/v1/sessions/{session_id}/ws", headers=other) as ws:
                ws.receive_json()


def test_a_stored_question_is_shown_again_and_answering_it_continues_the_work(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from api.db.models import TurnTraceModel
    from api.db.store import TurnTraceStore
    from api.services.turn_trace import (
        LEASE_TTL_SECONDS,
        TurnTraceAccumulator,
        begin_turn_trace,
    )

    question = {
        "question_id": "q_restart",
        "question_text": "Which repository should I clone?",
        "options": ["a/one", "b/two"],
        "is_multi_select": False,
        "default_recommended_option": None,
    }
    spawned: list[tuple[str, str]] = []
    monkeypatch.setattr(
        "api.turns.tasks._spawn_background_turn",
        lambda **kw: spawned.append((kw["session_id"], kw["prompt"])),
    )

    with TestClient(app) as client:
        created = client.post("/v1/sessions", json={"title": "asked"}, headers=HEADERS)
        session_id = created.json()["session_id"]
        db = client.app.state.db_manager  # type: ignore[attr-defined]

        async def store_question() -> None:
            trace = TurnTraceAccumulator(
                session_id=session_id,
                org_id="test_org",
                turn_index=1,
                started_at=int(time.time()),
            )
            await begin_turn_trace(db, trace)
            await TurnTraceStore(db).set_pending_decision(trace.trace_id, "test_org", question)
            # Its server is gone: the lease of the turn that asked ran out. Only now, or the
            # sweep of this server's start could resume a turn that has no question yet.
            async with db.session(tenant_org_id="test_org") as session:
                await session.execute(
                    update(TurnTraceModel)
                    .where(TurnTraceModel.id == trace.trace_id)
                    .values(heartbeat_at=int(time.time()) - LEASE_TTL_SECONDS - 1)
                )

        # The connection pool belongs to the server's event loop, so use that loop.
        client.portal.call(store_question)  # type: ignore[union-attr]

        with client.websocket_connect(f"/v1/sessions/{session_id}/ws", headers=HEADERS) as ws:
            sync = ws.receive_json()
            assert sync["pending_decision"] == question, "the question survives the restart"

            ws.send_json(
                {
                    "type": "answer_question",
                    "question_id": "q_restart",
                    "selected_options": ["b/two"],
                    "custom_text": "the private one",
                }
            )
            for _ in range(20):
                frame = ws.receive_json()
                if frame.get("event_type") == "decision_submitted":
                    break

        async def remaining() -> object:
            return await TurnTraceStore(db).latest_pending_decision(session_id, "test_org")

        assert client.portal.call(remaining) is None  # type: ignore[union-attr]

    # The server may also resume turns other tests left interrupted in this database.
    started = [prompt for session, prompt in spawned if session == session_id]
    assert len(started) == 1
    assert "Which repository should I clone?" in started[0] and "b/two" in started[0]
    assert "the private one" in started[0]


def test_mid_turn_websocket_reconnect_sees_running_turn_and_completed_steps() -> None:
    from api.services.turn_trace import (
        TurnTraceAccumulator,
        begin_turn_trace,
        record_running_tool_call,
    )

    with TestClient(app) as client:
        created = client.post("/v1/sessions", json={"title": "mid-turn-test"}, headers=HEADERS)
        session_id = created.json()["session_id"]
        db = client.app.state.db_manager  # type: ignore[attr-defined]

        tool_step = {
            "id": "step_1",
            "name": "bash_exec",
            "arguments": {"command": "git status"},
            "result": "On branch main\nnothing to commit",
            "status": "completed",
            "duration_ms": 120,
            "seq": 10,
        }

        async def setup_running_turn() -> None:
            trace = TurnTraceAccumulator(session_id=session_id, org_id="test_org", turn_index=1)
            await begin_turn_trace(db, trace)
            await record_running_tool_call(db, trace.trace_id, "test_org", tool_step)

        client.portal.call(setup_running_turn)  # type: ignore[union-attr]

        with client.websocket_connect(f"/v1/sessions/{session_id}/ws", headers=HEADERS) as ws:
            sync = ws.receive_json()
            assert sync["type"] == "sync"
            assert sync["session_id"] == session_id
            assert sync["running_turn"] is not None
            assert sync["running_turn"]["status"] == "running"
            assert sync["running_turn"]["turn_index"] == 1
            assert len(sync["running_turn"]["steps"]) == 1
            assert sync["running_turn"]["steps"][0]["name"] == "bash_exec"
            assert sync["running_turn"]["steps"][0]["result"] == "On branch main\nnothing to commit"


def test_a_member_who_lost_their_role_loses_it_on_the_open_socket_too(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from api.auth.session_manager import SESSION_COOKIE_NAME, create_session_token

    monkeypatch.setenv("LOCAL_AUTH_ENABLED", "true")
    started: list[str] = []
    monkeypatch.setattr(
        "api.turns.tasks._spawn_background_turn", lambda **kw: started.append(kw["session_id"])
    )
    admin = {**HEADERS, "X-Tenant-User-Id": "root", "X-User-Role": "admin"}

    with TestClient(app) as client:
        body = {"email": f"{uuid.uuid4().hex[:8]}@acme.test", "name": "Mel", "role": "member"}
        user_id = client.post("/v1/admin/users", json=body, headers=admin).json()["user"]["id"]
        # Signed in through the company's provider: the temporary password does not hold them.
        token = create_session_token(user_id, "test_org", roles=["member"], password_sign_in=False)
        cookie = {"Cookie": f"{SESSION_COOKIE_NAME}={token}"}
        session_id = client.post("/v1/sessions", json={"title": "t"}, headers=cookie).json()[
            "session_id"
        ]

        with client.websocket_connect(f"/v1/sessions/{session_id}/ws", headers=cookie) as ws:
            assert ws.receive_json()["type"] == "sync"
            demoted = client.patch(
                f"/v1/admin/users/{user_id}", json={"role": "viewer"}, headers=admin
            )
            assert demoted.status_code == 200, demoted.text
            ws.send_json({"type": "turn", "content": "one more thing"})
            # Answered in order: a turn that is accepted shows as a pong first, not as a hang.
            ws.send_json({"type": "ping"})
            answer = ws.receive_json()

    assert answer["type"] == "error" and "viewers" in answer["detail"]
    # The application also resumes, as it starts, a turn an earlier test left unfinished.
    assert session_id not in started
