"""The interactive terminal: a real PTY behind the session's access rules."""

from __future__ import annotations

import asyncio
import json
import os
import socket
import time
import uuid
from collections.abc import Iterator

import pytest
import uvicorn
from api.bootstrap.background import BackgroundServices
from api.main import app
from api.routers.terminal import STOPPING, _TerminalBridge
from api.services.terminal_shells import TerminalKey, TerminalShells
from fastapi.testclient import TestClient
from sandbox_driver.fake_driver import FakePty, FakeSandboxDriver
from starlette.websockets import WebSocketDisconnect
from websockets.asyncio.client import ClientConnection, connect

from specifications.interfaces.sandbox import ResourceLimits, WorkspaceSpec
from specifications.interfaces.session import SessionRecord

OWNER = {
    "X-Tenant-Org-Id": "test_org",
    "X-Tenant-User-Id": "member_user",
    "X-User-Role": "developer",
}
STRANGER = {**OWNER, "X-Tenant-User-Id": "user_1"}
READONLY = {**OWNER, "X-User-Role": "readonly"}
OTHER_ORG = {
    "X-Tenant-Org-Id": "usage_org",
    "X-Tenant-User-Id": "usage_user",
    "X-User-Role": "admin",
}


@pytest.fixture
def stack(tenant_rows: None) -> Iterator[tuple[TestClient, FakeSandboxDriver, str]]:
    with TestClient(app) as client:
        driver = FakeSandboxDriver()
        app.state.sandbox_driver = driver
        session_id = f"term_{uuid.uuid4().hex[:8]}"

        async def prepare() -> None:
            await app.state.session_store.create_session(
                SessionRecord(
                    session_id=session_id,
                    tenant_org_id="test_org",
                    tenant_user_id="member_user",
                    title="t",
                )
            )
            await driver.ensure_workspace(
                WorkspaceSpec(
                    session_id, "test_org", "member_user", "img", resources=ResourceLimits()
                )
            )
            await driver.start_sandbox(session_id)

        # Run on the application's own event loop: its database engine belongs to it.
        client.portal.call(prepare)
        yield client, driver, session_id


def _drain(ws) -> list[dict]:
    """Every frame until the server closes the socket."""
    frames = []
    while True:
        frame = ws.receive()
        frames.append(frame)
        if frame["type"] == "websocket.close":
            return frames


def _first_error(ws) -> dict[str, str]:
    return json.loads(ws.receive_text())


def test_keystrokes_reach_a_shell_and_its_output_comes_back(
    stack: tuple[TestClient, FakeSandboxDriver, str],
) -> None:
    client, driver, session_id = stack
    driver.script_command(
        "echo",
        __import__("specifications.interfaces.sandbox", fromlist=["ExecResult"]).ExecResult(
            0, "hello\n", "", 1
        ),
    )

    with client.websocket_connect(f"/v1/sessions/{session_id}/terminal", headers=OWNER) as ws:
        assert ws.receive_bytes() == b"$ "
        ws.send_bytes(b"echo hi\r")
        received = b""
        while b"hello" not in received:
            received += ws.receive_bytes()

    assert b"echo hi" in received, "keystrokes are echoed by the terminal"
    assert driver.exec_calls[-1][1] == "echo hi", "the line ran in the sandbox"


def test_resizing_reaches_the_shell(stack: tuple[TestClient, FakeSandboxDriver, str]) -> None:
    client, driver, session_id = stack

    with client.websocket_connect(
        f"/v1/sessions/{session_id}/terminal?cols=100&rows=30", headers=OWNER
    ) as ws:
        ws.receive_bytes()
        assert driver.ptys[-1].size == (100, 30)
        ws.send_text(json.dumps({"type": "resize", "cols": 132, "rows": 40}))
        ws.send_text(json.dumps({"type": "ping"}))
        assert json.loads(ws.receive_text()) == {"type": "pong"}
        assert driver.ptys[-1].size == (132, 40)


def test_the_shell_exiting_ends_the_connection(
    stack: tuple[TestClient, FakeSandboxDriver, str],
) -> None:
    client, driver, session_id = stack

    with client.websocket_connect(f"/v1/sessions/{session_id}/terminal", headers=OWNER) as ws:
        ws.receive_bytes()
        ws.send_bytes(b"exit\r")
        frames = _drain(ws)
    assert any("exit" in (f.get("text") or "") for f in frames)
    assert driver.ptys[-1].closed


def test_unauthenticated_callers_are_refused(
    stack: tuple[TestClient, FakeSandboxDriver, str],
) -> None:
    _, _, session_id = stack
    # Production-like: no dev identity and no trusted headers.
    import os

    from api.main import app as application

    saved = {
        k: os.environ.pop(k, None) for k in ("DEV_AUTH_BYPASS", "MAJORDOME_TRUST_PROXY_HEADERS")
    }
    try:
        with pytest.raises(WebSocketDisconnect):
            with TestClient(application).websocket_connect(f"/v1/sessions/{session_id}/terminal"):
                pass
    finally:
        for key, value in saved.items():
            if value is not None:
                os.environ[key] = value


@pytest.mark.parametrize(
    "headers", [STRANGER, READONLY, OTHER_ORG], ids=["stranger", "readonly", "other-org"]
)
def test_only_writers_of_the_session_in_its_org_may_open_a_terminal(
    stack: tuple[TestClient, FakeSandboxDriver, str], headers: dict[str, str]
) -> None:
    client, driver, session_id = stack

    with pytest.raises(WebSocketDisconnect):
        with client.websocket_connect(f"/v1/sessions/{session_id}/terminal", headers=headers):
            pass
    assert driver.ptys == [], "no shell was started for a refused caller"


def test_a_member_of_a_team_the_session_is_shared_with_opens_a_terminal(
    stack: tuple[TestClient, FakeSandboxDriver, str],
) -> None:
    client, driver, session_id = stack
    admin = {**OWNER, "X-Tenant-User-Id": "usage_admin", "X-User-Role": "admin"}
    team = client.post("/v1/teams", json={"name": f"Shell {session_id}"}, headers=admin).json()
    added = client.put(
        f"/v1/teams/{team['id']}/members/user_1", json={"role": "member"}, headers=admin
    )
    assert added.status_code == 200, added.text
    shared = client.put(
        f"/v1/sessions/{session_id}/sharing",
        json={"team_ids": [team["id"]]},
        headers={**OWNER, "X-Tenant-User-Id": "member_user"},
    )
    assert shared.status_code == 200, shared.text

    with client.websocket_connect(
        f"/v1/sessions/{session_id}/terminal", headers=STRANGER
    ) as terminal:
        assert terminal.receive_bytes() == b"$ "
    assert len(driver.ptys) == 1


@pytest.mark.setting("sandboxes.allow_terminal")
def test_the_org_can_disable_terminals(stack: tuple[TestClient, FakeSandboxDriver, str]) -> None:
    client, driver, session_id = stack
    saved = client.put(
        "/v1/admin/settings/sandboxes",
        json={"config": {"allow_terminal": False}},
        headers={**OWNER, "X-User-Role": "admin"},
    )
    assert saved.status_code == 200, saved.text

    with client.websocket_connect(f"/v1/sessions/{session_id}/terminal", headers=OWNER) as ws:
        assert _first_error(ws)["code"] == "disabled"
    assert driver.ptys == []


def test_a_stopped_sandbox_is_reported_not_started(
    stack: tuple[TestClient, FakeSandboxDriver, str],
) -> None:
    client, driver, session_id = stack
    client.portal.call(driver.hibernate_sandbox, session_id)

    with client.websocket_connect(f"/v1/sessions/{session_id}/terminal", headers=OWNER) as ws:
        error = _first_error(ws)
    assert error["code"] == "sandbox_not_running" and "Send a message" in error["detail"]


def test_drivers_without_a_terminal_say_so(
    stack: tuple[TestClient, FakeSandboxDriver, str],
) -> None:
    client, driver, session_id = stack

    async def no_pty(*_: object, **__: object) -> None:
        raise NotImplementedError

    driver.open_pty = no_pty  # type: ignore[method-assign]
    with client.websocket_connect(f"/v1/sessions/{session_id}/terminal", headers=OWNER) as ws:
        assert _first_error(ws)["code"] == "unsupported"


def test_each_session_has_a_cap_on_open_terminals(
    stack: tuple[TestClient, FakeSandboxDriver, str],
) -> None:
    from api.routers import terminal

    client, _, session_id = stack
    url = f"/v1/sessions/{session_id}/terminal"
    with (
        client.websocket_connect(url, headers=OWNER) as first,
        client.websocket_connect(url, headers=OWNER) as second,
    ):
        first.receive_bytes()
        second.receive_bytes()
        assert terminal.MAX_TERMINALS_PER_SESSION == 2
        with client.websocket_connect(url, headers=OWNER) as third:
            assert _first_error(third)["code"] == "too_many"


def test_idle_terminals_are_closed(
    stack: tuple[TestClient, FakeSandboxDriver, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    client, driver, session_id = stack
    monkeypatch.setenv("MAJORDOME_TERMINAL_IDLE_SECONDS", "0.2")

    with client.websocket_connect(f"/v1/sessions/{session_id}/terminal", headers=OWNER) as ws:
        ws.receive_bytes()
        frames = _drain(ws)
    assert any('"idle"' in (f.get("text") or "") for f in frames)
    assert driver.ptys[-1].closed


def test_a_command_that_runs_without_typing_is_not_ended_by_the_idle_limit(
    stack: tuple[TestClient, FakeSandboxDriver, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    client, driver, session_id = stack
    monkeypatch.setenv("MAJORDOME_TERMINAL_IDLE_SECONDS", "0.2")

    with client.websocket_connect(f"/v1/sessions/{session_id}/terminal", headers=OWNER) as ws:
        ws.receive_bytes()
        pty = driver.ptys[-1]
        pty.running = True  # a build
        assert not _until_closed(pty, 1.0)
        ws.send_text(json.dumps({"type": "ping"}))
        assert json.loads(ws.receive_text()) == {"type": "pong"}

        pty.running = False
        frames = _drain(ws)
    assert any('"idle"' in (f.get("text") or "") for f in frames)
    assert pty.closed


def test_a_withdrawn_collaborator_loses_the_open_shell(
    stack: tuple[TestClient, FakeSandboxDriver, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    client, driver, session_id = stack
    monkeypatch.setattr("api.sockets.live_access.ACCESS_CHECK_SECONDS", 0.05)
    monkeypatch.setenv("MAJORDOME_TERMINAL_IDLE_SECONDS", "5")
    path = f"/v1/sessions/{session_id}"

    def share_with(*people: str) -> None:
        body = {"is_shared": False, "collaborators": list(people)}
        assert client.post(f"{path}/share", json=body, headers=OWNER).status_code == 200

    share_with("user_1")
    with client.websocket_connect(f"{path}/terminal", headers=STRANGER) as ws:
        assert ws.receive_bytes() == b"$ "
        time.sleep(0.2)
        ws.send_text(json.dumps({"type": "ping"}))
        assert json.loads(ws.receive_text()) == {"type": "pong"}, "a collaborator keeps the shell"

        store = app.state.session_store
        read = store.get_session

        async def failing(*args: object, **kwargs: object) -> None:
            raise ConnectionError("the database is restarting")

        monkeypatch.setattr(store, "get_session", failing)
        time.sleep(0.2)
        monkeypatch.setattr(store, "get_session", read)
        ws.send_text(json.dumps({"type": "ping"}))
        assert json.loads(ws.receive_text()) == {"type": "pong"}, "a failed check is no refusal"

        share_with()
        frames = _drain(ws)
    assert any("access withdrawn" in (f.get("text") or "") for f in frames)
    assert driver.ptys[-1].closed


@pytest.mark.skipif(not os.getenv("TEST_DATABASE_URL"), reason="the audit log needs PostgreSQL")
def test_opening_and_closing_a_terminal_is_audited(
    stack: tuple[TestClient, FakeSandboxDriver, str],
) -> None:
    client, _, session_id = stack
    with client.websocket_connect(f"/v1/sessions/{session_id}/terminal", headers=OWNER) as ws:
        ws.receive_bytes()

    admin = {**OWNER, "X-User-Role": "admin"}
    summaries: list[str] = []
    for _ in range(30):  # the close is recorded just after the socket shuts
        events = client.get("/v1/admin/audit?limit=100", headers=admin).json().get("events", [])
        summaries = [e["result_summary"] for e in events if e.get("tool_name") == "terminal"]
        if any("closed the terminal" in line for line in summaries):
            break
        time.sleep(0.1)
    assert any("opened" in line for line in summaries)
    assert any("closed the terminal" in line for line in summaries)


def test_the_old_fake_terminal_input_frame_is_gone(
    stack: tuple[TestClient, FakeSandboxDriver, str],
) -> None:
    """The session socket used to broadcast typed characters to everyone as if they were output."""
    client, _, session_id = stack
    with client.websocket_connect(f"/v1/sessions/{session_id}/ws", headers=OWNER) as ws:
        ws.receive_json()  # sync
        ws.send_json({"type": "terminal_input", "data": "rm -rf /\r"})
        ws.send_json({"type": "ping"})
        assert ws.receive_json() == {"type": "pong"}, "ignored, not echoed to subscribers"


def _until_closed(pty: object, seconds: float = 3.0) -> bool:
    deadline = time.monotonic() + seconds
    while not pty.closed and time.monotonic() < deadline:  # type: ignore[attr-defined]
        time.sleep(0.02)
    return bool(pty.closed)  # type: ignore[attr-defined]


def test_a_terminal_reopened_shortly_after_is_the_same_shell(
    stack: tuple[TestClient, FakeSandboxDriver, str],
) -> None:
    """A page reload must not lose the shell; only its owner gets it back."""
    client, driver, session_id = stack
    url = f"/v1/sessions/{session_id}/terminal?terminal_id=tab-1"
    with client.websocket_connect(url, headers=OWNER) as ws:
        ws.receive_bytes()
        ws.send_bytes(b"echo kept-output\n")
        seen = b""
        while b"kept-output\r\n$ " not in seen:
            seen += ws.receive_bytes()

    with client.websocket_connect(url, headers=OWNER) as ws:
        assert b"kept-output" in ws.receive_bytes(), "what was on screen is shown again"
        ws.send_bytes(b"echo again\n")
        seen = b""
        while b"again\r\n$ " not in seen:
            seen += ws.receive_bytes()
    assert len(driver.ptys) == 1
    assert not driver.ptys[0].closed

    with client.websocket_connect(url, headers={**STRANGER, "X-User-Role": "admin"}) as ws:
        ws.receive_bytes()
        assert len(driver.ptys) == 2, "another person's terminal of the same name is their own"


async def test_of_two_connections_opening_one_terminal_at_once_the_first_is_told_to_go() -> None:
    """Neither found a shell to take back, so both opened one: a viewer left on the shell that
    lost would wait, silent, until the idle limit."""
    shells, driver = TerminalShells(), FakeSandboxDriver()
    key = TerminalKey("s1", "org", "user", "tab-1")
    lost, kept = FakePty(driver, "s1", 80, 24), FakePty(driver, "s1", 80, 24)
    first = await shells.add(key, lost)
    _, watching = first.attach()

    second = await shells.add(key, kept)

    assert await asyncio.wait_for(watching.get(), 2) is None
    await shells.release(key, first, watching, 30)
    assert lost.closed and not kept.closed
    assert await shells.reclaim(key) is second
    # A connection still on its way to the shell that was closed is told so as well.
    assert await asyncio.wait_for(first.attach()[1].get(), 2) == b""
    await shells.shut_down()


def test_a_terminal_whose_connection_failed_can_be_returned_to(
    stack: tuple[TestClient, FakeSandboxDriver, str],
) -> None:
    client, driver, session_id = stack
    url = f"/v1/sessions/{session_id}/terminal?terminal_id=tab-1"
    with client.websocket_connect(url, headers=OWNER) as ws:
        ws.receive_bytes()
        ws.send_bytes(b"x" * (64 * 1024 + 1))  # a paste over the limit
        assert any('"error"' in (f.get("text") or "") for f in _drain(ws))

    with client.websocket_connect(url, headers=OWNER) as ws:
        ws.receive_bytes()
    assert len(driver.ptys) == 1 and not driver.ptys[0].closed


async def test_stopping_the_api_ends_only_shells_nothing_runs_in() -> None:
    shells, driver = TerminalShells(), FakeSandboxDriver()
    waiting, building = FakePty(driver, "s1", 80, 24), FakePty(driver, "s1", 80, 24)
    building.running = True
    await shells.add(TerminalKey("s1", "org", "user", "tab-1"), waiting)
    await shells.add(TerminalKey("s1", "org", "user", "tab-2"), building)

    await shells.shut_down()

    assert waiting.closed and not building.closed


def test_a_terminal_nobody_returns_to_is_closed(
    stack: tuple[TestClient, FakeSandboxDriver, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    client, driver, session_id = stack
    monkeypatch.setenv("MAJORDOME_TERMINAL_RECONNECT_SECONDS", "0.2")
    base = f"/v1/sessions/{session_id}/terminal"

    with client.websocket_connect(f"{base}?terminal_id=tab-1", headers=OWNER) as ws:
        ws.receive_bytes()
    assert not driver.ptys[0].closed, "kept for a reload"
    assert _until_closed(driver.ptys[0])

    with client.websocket_connect(base, headers=OWNER) as ws:
        ws.receive_bytes()
    assert _until_closed(driver.ptys[1], 1.0), "a terminal with no name cannot be returned to"


def test_kept_shells_make_room_for_a_new_terminal(
    stack: tuple[TestClient, FakeSandboxDriver, str],
) -> None:
    client, driver, session_id = stack
    base = f"/v1/sessions/{session_id}/terminal"
    for name in ("a", "b"):
        with client.websocket_connect(f"{base}?terminal_id={name}", headers=OWNER) as ws:
            ws.receive_bytes()

    with client.websocket_connect(f"{base}?terminal_id=c", headers=OWNER) as ws:
        assert ws.receive_bytes() == b"$ "
    assert [pty.closed for pty in driver.ptys] == [True, False, False]


# The test client adds its own handshake headers to the dictionary it is given.
_OWNER_OVER_THE_NETWORK = dict(OWNER)


class _Served:
    """The API under uvicorn, stopped as by SIGTERM: it closes the sockets, then the app stops."""

    def __init__(self, driver: FakeSandboxDriver, session_id: str) -> None:
        self._driver, self._session_id = driver, session_id
        listener = socket.create_server(("127.0.0.1", 0))
        self._url = f"ws://127.0.0.1:{listener.getsockname()[1]}/v1/sessions/{session_id}/terminal"
        self._server = uvicorn.Server(uvicorn.Config(app, log_level="warning"))
        self._running = asyncio.create_task(self._server.serve([listener]))

    async def start(self) -> None:
        while not self._server.started:  # noqa: ASYNC110 - uvicorn has a flag, no event
            await asyncio.sleep(0.02)
        app.state.sandbox_driver = self._driver
        await app.state.session_store.create_session(
            SessionRecord(self._session_id, "test_org", "member_user", title="t")
        )
        await self._driver.ensure_workspace(
            WorkspaceSpec(
                self._session_id, "test_org", "member_user", "img", resources=ResourceLimits()
            )
        )
        await self._driver.start_sandbox(self._session_id)

    async def open(self, query: str) -> tuple[ClientConnection, FakePty]:
        ws = await connect(self._url + query, additional_headers=_OWNER_OVER_THE_NETWORK)
        assert await ws.recv() == b"$ "
        return ws, self._driver.ptys[-1]

    async def stop(self) -> None:
        self._server.should_exit = True
        await asyncio.wait_for(self._running, 30)


@pytest.mark.parametrize(
    ("query", "reconnect_seconds"),
    [("?terminal_id=tab-1", "0.2"), ("?terminal_id=tab-1", "0"), ("", "30")],
    ids=["reconnect delay shorter than the drain", "no reconnect delay", "terminal with no name"],
)
async def test_stopping_the_api_while_turns_finish_ends_no_running_command(
    tenant_rows: None, monkeypatch: pytest.MonkeyPatch, query: str, reconnect_seconds: str
) -> None:
    monkeypatch.setenv("MAJORDOME_TERMINAL_RECONNECT_SECONDS", reconnect_seconds)

    async def a_turn_is_running(self: BackgroundServices, seconds: float) -> int:
        await asyncio.sleep(1)
        return 0

    monkeypatch.setattr(BackgroundServices, "wait_for_running_turns", a_turn_is_running)
    served = _Served(FakeSandboxDriver(), f"term_{uuid.uuid4().hex[:8]}")
    await served.start()
    ws, building = await served.open(query)
    building.running = True

    async def keep_printing() -> None:
        while True:
            building.print(b"compiling\r\n" * 100)
            await asyncio.sleep(0.001)

    async def keep_reading() -> None:
        async for _ in ws:
            pass

    printing, reading = asyncio.create_task(keep_printing()), asyncio.create_task(keep_reading())
    other, waiting = await served.open("?terminal_id=tab-2")
    await asyncio.sleep(0.1)

    await served.stop()

    printing.cancel()
    await asyncio.gather(printing, reading, return_exceptions=True)
    await other.close()
    assert waiting.closed, "a shell at its prompt is ended"
    assert not building.closed


async def test_a_failed_send_waits_to_hear_who_ended_the_connection() -> None:
    """While a command prints, the send can fail before the server's notice is received."""

    class Stopping:
        async def send_bytes(self, _: bytes) -> None:
            raise WebSocketDisconnect(1006)

        async def receive(self) -> dict[str, object]:
            await asyncio.sleep(0.05)
            return {"type": "websocket.disconnect", "code": 1012}

    async def allowed() -> None:
        pass

    shells, driver = TerminalShells(), FakeSandboxDriver()
    shell = await shells.add(TerminalKey("s1", "org", "user", ""), FakePty(driver, "s1", 80, 24))
    _, output = shell.attach()

    bridge = _TerminalBridge(Stopping(), shell, output, allowed)  # type: ignore[arg-type]

    assert await asyncio.wait_for(bridge.run(), 5) == STOPPING
    await shells.shut_down()


async def test_a_page_that_left_before_the_api_stopped_does_not_end_the_command_during_the_drain(
    tenant_rows: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A reload that reached another replica looks the same as a page closed for good."""
    monkeypatch.setenv("MAJORDOME_TERMINAL_RECONNECT_SECONDS", "0.8")

    async def a_turn_is_running(self: BackgroundServices, seconds: float) -> int:
        await asyncio.sleep(1.5)
        return 0

    monkeypatch.setattr(BackgroundServices, "wait_for_running_turns", a_turn_is_running)
    served = _Served(FakeSandboxDriver(), f"term_{uuid.uuid4().hex[:8]}")
    await served.start()
    ws, building = await served.open("?terminal_id=tab-1")
    building.running = True
    await ws.close()

    await served.stop()

    assert not building.closed


def test_a_reload_that_leaves_at_once_does_not_end_the_shell(
    stack: tuple[TestClient, FakeSandboxDriver, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    client, driver, session_id = stack
    url = f"/v1/sessions/{session_id}/terminal?terminal_id=tab-1"
    with client.websocket_connect(url, headers=OWNER) as ws:
        ws.receive_bytes()

    async def gone(*_: object, **__: object) -> None:
        raise WebSocketDisconnect(1006)

    with monkeypatch.context() as broken:
        broken.setattr("starlette.websockets.WebSocket.send_bytes", gone)
        with pytest.raises(WebSocketDisconnect):
            with client.websocket_connect(url, headers=OWNER) as ws:
                ws.receive_bytes()
    assert not driver.ptys[0].closed


def test_an_open_terminal_keeps_its_sandbox_from_the_idle_pause(
    stack: tuple[TestClient, FakeSandboxDriver, str],
) -> None:
    client, driver, session_id = stack
    path = f"/v1/sessions/{session_id}/terminal"

    def sweep() -> list[str]:
        # Long after the last command: only someone at work can hold it.
        driver._last_activity[session_id] = time.time() - 7200
        return client.portal.call(driver.pause_inactive_sandboxes, 1800.0)

    with client.websocket_connect(f"{path}?terminal_id=one", headers=OWNER) as first:
        first.receive_bytes()
        with client.websocket_connect(f"{path}?terminal_id=two", headers=OWNER) as second:
            second.receive_bytes()
        assert sweep() == []
    assert sweep() == [], "a page that reloads finds its shell"
    driver._holds.clear()
    driver._held_until.clear()
    assert sweep() == [session_id]


def test_a_terminal_opened_by_a_process_that_ran_no_turn_has_the_sessions_variables(
    stack: tuple[TestClient, FakeSandboxDriver, str],
) -> None:
    from api.services.sandbox_catalogue import SandboxCatalogue

    client, driver, session_id = stack
    store = app.state.session_store
    name = f"Vars {uuid.uuid4().hex[:6]}"

    async def prepare() -> None:
        catalogue = SandboxCatalogue(app.state.db_manager)
        entry = await catalogue.create(
            "test_org",
            name=name,
            image="img",
            env=[{"name": "BUILD_FLAVOUR", "value": "invented", "secret": False}],
        )

        def used(record: SessionRecord) -> None:
            record.metadata = {
                "sandbox_type_applied": entry.id,
                "agent_env": {"CHOSEN_BY_AGENT": "yes"},
            }

        await store.mutate_session(session_id, "test_org", used)

    client.portal.call(prepare)
    assert not driver.has_session_env(session_id)
    with client.websocket_connect(f"/v1/sessions/{session_id}/terminal", headers=OWNER) as ws:
        ws.receive_bytes()
        variables = driver.merged_env(session_id, None)
    assert variables["BUILD_FLAVOUR"] == "invented"
    assert variables["CHOSEN_BY_AGENT"] == "yes"
