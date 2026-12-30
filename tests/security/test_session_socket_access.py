"""The session socket lets a person do what the REST API lets them do, at the moment they do it."""

from __future__ import annotations

import time
from collections.abc import Iterator
from typing import Any

import pytest
from api.auth.session_manager import SESSION_COOKIE_NAME, create_session_token
from api.main import app
from api.services.session_support import apply_sharing
from api.services.session_updates import publish_sharing_change
from api.sockets.session_socket import WRITE_FRAMES, SessionSocket
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from specifications.interfaces.events import EventType, SessionEvent
from specifications.interfaces.session import PUBLIC_THREAD_KEY, SessionRecord, SessionSource

ORG = "org_socket"
FRAME_FIELDS: dict[str, Any] = {
    "content": "delete everything",
    "message_id": "m1",
    "question_id": "q1",
    "action_id": "a1",
    "approved": True,
    "is_shared": True,
    "collaborators": [],
}
SPELLINGS = [{"type": name} for name in sorted(WRITE_FRAMES)] + [
    {"action": "turn"},
    {"action": "cancel"},
    {"type": "unknown", "action": "turn"},
]
PEOPLE = {
    "owner": "member",
    "collaborator": "member",
    "administrator": "admin",
    "link_reader": "member",
    "viewer_collaborator": "viewer",
}
WRITERS = {"owner", "collaborator", "administrator"}
SHARERS = {"owner", "administrator"}


@pytest.fixture
def server(monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    for name in ("DEV_AUTH_BYPASS", "MAJORDOME_TRUST_PROXY_HEADERS"):
        monkeypatch.delenv(name, raising=False)
    # Without a database, so a person's role is the one their session states.
    for name in ("DATABASE_URL", "TEST_DATABASE_URL"):
        monkeypatch.delenv(name, raising=False)
    with TestClient(app) as client:
        yield client


@pytest.fixture
def turns(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    started: list[str] = []
    monkeypatch.setattr(
        "api.turns.tasks._spawn_background_turn", lambda **kw: started.append(kw["prompt"])
    )
    return started


def _headers(user: str) -> dict[str, str]:
    token = create_session_token(user, ORG, roles=[PEOPLE.get(user, "member")])
    return {"Cookie": f"{SESSION_COOKIE_NAME}={token}"}


def _chat_session(server: TestClient, session_id: str) -> str:
    """As a public chat thread's: any member may read it, those who take part may write."""
    record = SessionRecord(
        session_id=session_id,
        tenant_org_id=ORG,
        tenant_user_id="owner",
        source=SessionSource.SLACK,
        title="thread",
        collaborators=["collaborator", "viewer_collaborator"],
        metadata={PUBLIC_THREAD_KEY: True},
    )
    server.portal.call(server.app.state.session_store.create_session, record)  # type: ignore
    return session_id


def _refusals(ws: Any, frame: dict[str, Any]) -> list[str]:
    """What the socket refuses before the pong that follows ``frame``. "Nothing waits on it" is
    not a refusal: it answers someone who was allowed to ask."""
    ws.send_json({**FRAME_FIELDS, **frame})
    ws.send_json({"type": "ping"})
    refused = []
    while (answer := ws.receive_json()).get("type") != "pong":
        if answer.get("type") == "error" and not str(answer.get("code")).endswith("_unanswered"):
            refused.append(answer["detail"])
    return refused


def _until_closed(ws: Any) -> tuple[int, list[dict[str, Any]]]:
    """The code the server closes with, and the frames sent before it. Fails when it stays open:
    each ping is answered, so reading never waits for a frame that does not come."""
    frames: list[dict[str, Any]] = []
    deadline = time.monotonic() + 5
    try:
        while time.monotonic() < deadline:
            ws.send_json({"type": "ping"})
            while (frame := ws.receive_json()).get("type") != "pong":
                frames.append(frame)
            time.sleep(0.02)
    except WebSocketDisconnect as closed:
        return closed.code, frames
    pytest.fail(f"the socket is still open, and received {frames}")


@pytest.mark.parametrize("person", PEOPLE)
def test_the_socket_and_the_rest_api_agree(
    server: TestClient, turns: list[str], person: str
) -> None:
    session_id = _chat_session(server, f"s_{person}")
    path = f"/v1/sessions/{session_id}"
    rest = server.post(f"{path}/turns", json={"prompt": "x"}, headers=_headers(person))
    assert rest.status_code == (200 if person in WRITERS else 403), rest.text
    turns.clear()

    refused = {}
    with server.websocket_connect(f"{path}/ws", headers=_headers(person)) as ws:
        assert ws.receive_json()["type"] == "sync"
        for frame in SPELLINGS:
            if "type" in frame and frame["type"] in WRITE_FRAMES:
                refused[frame["type"]] = bool(_refusals(ws, frame))
            else:
                before = len(turns)
                _refusals(ws, frame)
                assert len(turns) == before, f"{frame} is no way around the check"

    may_write, may_share = person in WRITERS, person in SHARERS
    assert refused == {
        name: not (may_share if name == "share" else may_write) for name in WRITE_FRAMES
    }
    assert bool(turns) is may_write


@pytest.mark.parametrize("route", ["share", "sharing", "patch"])
def test_a_withdrawn_collaborator_loses_the_open_socket(
    server: TestClient, turns: list[str], route: str
) -> None:
    created = server.post(
        "/v1/sessions",
        json={"title": "t", "session_id": f"s_withdrawn_{route}"},
        headers=_headers("owner"),
    ).json()
    path = f"/v1/sessions/{created['session_id']}"
    shared = {"is_shared": False, "collaborators": ["guest"]}
    assert server.post(f"{path}/share", json=shared, headers=_headers("owner")).status_code == 200

    with server.websocket_connect(f"{path}/ws", headers=_headers("guest")) as ws:
        assert ws.receive_json()["type"] == "sync"
        nobody: dict[str, Any] = {"is_shared": False, "collaborators": []}
        if route == "sharing":
            nobody = {"org_wide": False, "emails": [], "team_ids": []}
        method, address = {
            "share": ("POST", f"{path}/share"),
            "sharing": ("PUT", f"{path}/sharing"),
            "patch": ("PATCH", path),
        }[route]
        withdrawn = server.request(method, address, json=nobody, headers=_headers("owner"))
        assert withdrawn.status_code == 200, withdrawn.text
        code, frames = _until_closed(ws)
    assert code == 1008
    assert "session_updated" not in [frame.get("event_type") for frame in frames]
    assert turns == []


def _team_session(server: TestClient) -> tuple[str, str]:
    """A session ``guest`` reads through a team only: its path, and that of their membership."""
    root = _headers("administrator")
    team = server.post("/v1/teams", json={"name": f"T{time.monotonic_ns()}"}, headers=root).json()
    membership = f"/v1/teams/{team['id']}/members/guest"
    joined = server.put(membership, json={"role": "member"}, headers=root)
    assert joined.status_code == 200, joined.text
    created = server.post("/v1/sessions", json={"title": "t"}, headers=_headers("owner")).json()
    path = f"/v1/sessions/{created['session_id']}"
    sharing = {"org_wide": False, "emails": [], "team_ids": [team["id"]]}
    shared = server.put(f"{path}/sharing", json=sharing, headers=_headers("owner"))
    assert shared.status_code == 200, shared.text
    return path, membership


@pytest.mark.parametrize("resumes", [False, True])
def test_someone_removed_from_the_team_loses_the_open_socket(
    server: TestClient, monkeypatch: pytest.MonkeyPatch, resumes: bool
) -> None:
    # No event tells the socket: it asks from time to time, and before it replays anything.
    period = 60 if resumes else 0.05
    monkeypatch.setattr("api.sockets.live_access.ACCESS_CHECK_SECONDS", period)
    path, membership = _team_session(server)
    with server.websocket_connect(f"{path}/ws", headers=_headers("guest")) as ws:
        assert ws.receive_json()["type"] == "sync"
        time.sleep(0.2)
        ws.send_json({"type": "resume", "last_seq": 0})
        assert ws.receive_json()["type"] == "replay", "a member of the team keeps it"

        assert server.delete(membership, headers=_headers("administrator")).status_code == 204
        if resumes:
            ws.send_json({"type": "resume", "last_seq": 0})
        code, frames = _until_closed(ws)
    assert (code, frames) == (1008, [])


def test_a_session_unshared_while_the_socket_opens_is_not_sent(
    server: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    created = server.post("/v1/sessions", json={"title": "t"}, headers=_headers("owner")).json()
    session_id = created["session_id"]
    path = f"/v1/sessions/{session_id}"
    shared = {"is_shared": False, "collaborators": ["guest"]}
    assert server.post(f"{path}/share", json=shared, headers=_headers("owner")).status_code == 200
    read_running_turn = SessionSocket._read_running_turn

    async def unshared_meanwhile(socket: SessionSocket) -> dict[str, Any] | None:
        updated = await socket._store.mutate_session(
            session_id, ORG, lambda record: apply_sharing(record, False, [])
        )
        assert updated is not None
        await publish_sharing_change(socket._event_bus, updated)
        return await read_running_turn(socket)

    monkeypatch.setattr(SessionSocket, "_read_running_turn", unshared_meanwhile)
    with server.websocket_connect(f"{path}/ws", headers=_headers("guest")) as ws:
        assert _until_closed(ws) == (1008, [])


def test_a_store_that_fails_for_a_moment_neither_hides_events_nor_lets_a_write_through(
    server: TestClient, turns: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    path = f"/v1/sessions/{_chat_session(server, 's_blip')}"
    store = server.app.state.session_store  # type: ignore[attr-defined]
    read = store.get_session

    async def failing(session_id: str, *args: Any, **kwargs: Any) -> Any:
        if kwargs.get("include_history") is False:  # the check on an open socket
            raise ConnectionError("the database is restarting")
        return await read(session_id, *args, **kwargs)

    with server.websocket_connect(f"{path}/ws", headers=_headers("owner")) as ws:
        assert ws.receive_json()["type"] == "sync"
        monkeypatch.setattr(store, "get_session", failing)
        assert _refusals(ws, {"type": "turn"}), "the person is told, and nothing runs"
        assert turns == []

        updated = SessionEvent(
            session_id="s_blip", event_type=EventType.SESSION_UPDATED, payload={"title": "new"}
        )
        server.portal.call(server.app.state.event_bus.publish, updated)  # type: ignore
        with pytest.raises(WebSocketDisconnect) as closed:
            while True:
                ws.receive_json()
    assert closed.value.code == 1011, "the cockpit reconnects on it, unlike on 1008"


@pytest.mark.parametrize("person", PEOPLE)
def test_a_reader_is_told_on_connecting_whether_they_may_write(
    server: TestClient, person: str
) -> None:
    session_id = _chat_session(server, f"s_told_{person}")
    with server.websocket_connect(f"/v1/sessions/{session_id}/ws", headers=_headers(person)) as ws:
        reason = ws.receive_json()["read_only"]
    assert (reason is None) is (person in WRITERS), reason
    if person == "viewer_collaborator":
        assert "role" in reason


@pytest.mark.parametrize(
    ("path", "who", "said"),
    [
        ("/v1/sidebar/ws", None, "Unauthorized"),
        ("/v1/sessions/{}/ws", None, "Unauthorized"),
        ("/v1/sessions/{}/ws", "stranger", "Forbidden"),
        ("/v1/sessions/s_nowhere/ws", "owner", "Session not found"),
    ],
)
def test_a_refused_page_hears_why(
    server: TestClient, path: str, who: str | None, said: str
) -> None:
    """A browser reports a connection refused before it is accepted as lost (1006), and a page
    that hears only that tries again for ever."""
    record = SessionRecord("s_private", tenant_org_id=ORG, tenant_user_id="owner", title="mine")
    server.portal.call(server.app.state.session_store.create_session, record)  # type: ignore
    headers = _headers(who) if who else {}
    with server.websocket_connect(path.format("s_private"), headers=headers) as ws:
        with pytest.raises(WebSocketDisconnect) as closed:
            ws.receive_json()
    assert closed.value.code == 1008
    assert str(closed.value.reason).startswith(said)


def test_a_collaborator_chooses_the_agent_and_model_but_not_the_supervision(
    server: TestClient,
) -> None:
    path = f"/v1/sessions/{_chat_session(server, 's_choices')}"
    chosen = {"inference_mode": "direct", "selected_model": "stub/other", "agent_id": "a1"}
    for metadata, expected in ((chosen, 200), ({**chosen, "permission_mode": "bypass"}, 403)):
        saved = server.patch(path, json={"metadata": metadata}, headers=_headers("collaborator"))
        assert saved.status_code == expected, saved.text
    kept = server.get(path, headers=_headers("owner")).json()["metadata"]
    assert kept["selected_model"] == "stub/other"
    assert "permission_mode" not in kept
