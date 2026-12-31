"""Interactive terminal into a session's sandbox, over a WebSocket.

Frames: binary client -> server is keystrokes, binary server -> client is terminal output; text
frames carry JSON control (`{"type":"resize","cols":..,"rows":..}`, `{"type":"ping"}`) and the
server's `{"type":"error"|"exit"|"pong"}`. The shell is the sandbox's own, with exactly the
agent's user, limits and network rules, so the terminal grants a member nothing the agent does
not already have - but it is still a shell, so it is gated like a write to the session: the
caller must be authenticated, hold write access to the session in their organization, not be
read-only, and the organization must not have disabled terminals. That access is checked again
while the terminal is open, and the shell closes when it is gone. Opening and closing one is
audited. Terminal bytes are never stored.

Closing a terminal ends what runs in it. A client that names its terminal (``terminal_id``) and
reconnects shortly after losing the socket, as a page reload does, gets the same shell back. The
idle limit closes only a shell nothing runs in: a long build is never ended because nobody typed.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable

import anyio
from fastapi import APIRouter, HTTPException, Query, WebSocket

from api.auth.access import _check_session_access
from api.auth.api_tokens import GUEST_TOKEN_SOURCE
from api.auth.context import RequestContext
from api.auth.identity import (
    attach_api_token_identity,
    resolve_identity,
    resolve_token_identity,
)
from api.auth.roles import with_live_roles
from api.db.session import current_tenant_org_id
from api.services.audit import AuditService
from api.services.git_gateway_config import ensure_gateway_config
from api.services.git_gateway_env import github_api_url_of
from api.services.session_env import restore_session_env
from api.services.settings import effective_settings
from api.services.terminal_shells import (
    Output,
    Shell,
    TerminalKey,
    TerminalShells,
    reconnect_seconds,
)
from api.sockets.live_access import current_access, until_withdrawn
from specifications.interfaces.sandbox import PtyChannel, SandboxDriverProtocol, SandboxStatus
from specifications.interfaces.session import SessionRecord

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/v1", tags=["Terminal"])

MAX_INPUT_CHUNK_BYTES = 64 * 1024
MAX_TERMINALS_PER_SESSION = 2
DEFAULT_IDLE_SECONDS = 900
# The close code (RFC 6455, "service restart") the server gives every socket when it stops.
SERVICE_RESTART = 1012
STOPPING = "API stopping"
# A failed send is followed by the notice of the disconnect, which says who ended it.
DISCONNECT_NOTICE_SECONDS = 5
HOLD_SECONDS = 300
HOLD_HEARTBEAT_SECONDS = 60
shells = TerminalShells()


def _idle_limit_seconds() -> float:
    return float(os.getenv("MAJORDOME_TERMINAL_IDLE_SECONDS") or DEFAULT_IDLE_SECONDS)


async def _refuse(websocket: WebSocket, code: str, detail: str) -> None:
    """Tell the client why, then close (after accept, so the browser can read the reason)."""
    await websocket.accept()
    await websocket.send_json({"type": "error", "code": code, "detail": detail})
    await websocket.close(code=1008)


async def _authorise(
    websocket: WebSocket, session_id: str, token: str
) -> tuple[RequestContext, SessionRecord] | None:
    """The caller, when they may write to this session, and it; otherwise the socket is closed."""
    app_state = websocket.app.state
    await attach_api_token_identity(websocket, getattr(app_state, "db_manager", None), token)
    caller = resolve_identity(websocket) or resolve_token_identity(token)
    if caller is not None:
        caller = await with_live_roles(caller, getattr(app_state, "db_manager", None))
    if caller is None:
        await websocket.close(code=1008, reason="Unauthorized: authentication required")
        return None
    if caller.source == GUEST_TOKEN_SOURCE:
        await websocket.close(code=1008, reason="Forbidden: a guest token cannot open a terminal")
        return None
    # The tenant middleware only covers HTTP; bind the organization for row-level security.
    current_tenant_org_id.set(caller.org_id)

    try:
        record = await _require_shell_access(websocket, caller, token, session_id)
    except HTTPException as err:
        missing = err.status_code == 404
        reason = "Session not found" if missing else "Forbidden: terminal needs write access"
        await websocket.close(code=1008, reason=reason)
        return None
    return caller, record


async def _require_shell_access(
    websocket: WebSocket, caller: RequestContext, token: str, session_id: str
) -> SessionRecord:
    """Writing to a sandbox is a write to the session: owners, collaborators and admins."""
    roles, record = await current_access(websocket, caller, token, session_id)
    _check_session_access(record, caller.user_id, roles, require_write=True)
    return record


async def _open_shell(
    websocket: WebSocket,
    caller: RequestContext,
    record: SessionRecord,
    key: TerminalKey,
    cols: int,
    rows: int,
) -> Shell | None:
    """The caller's shell (the one they left, or a new one), or tell the client why not."""
    app_state = websocket.app.state
    db_mgr = getattr(app_state, "db_manager", None)
    if not (await effective_settings(db_mgr, caller.org_id, "sandboxes")).get("allow_terminal"):
        await _refuse(websocket, "disabled", "Terminals are disabled by your organization.")
        return None
    driver = getattr(app_state, "sandbox_driver", None)
    if driver is None or await driver.get_status(key.session_id) != SandboxStatus.RUNNING:
        await _refuse(
            websocket,
            "sandbox_not_running",
            "The sandbox is not running. Send a message to start it, then open the terminal.",
        )
        return None
    if (kept := await shells.reclaim(key)) is not None:
        with contextlib.suppress(Exception):
            await kept.pty.resize(cols, rows)
        return kept
    if not await shells.make_room(key.session_id, MAX_TERMINALS_PER_SESSION):
        await _refuse(websocket, "too_many", "This session already has the maximum open terminals.")
        return None
    await restore_session_env(driver, db_mgr, record)
    # The shell's git reads the gateway file; one left by a turn hours ago holds a spent capability.
    await ensure_gateway_config(
        driver,
        key.session_id,
        org_id=caller.org_id,
        user_id=caller.user_id,
        api_url=github_api_url_of(getattr(app_state, "git_engine", None)),
    )
    try:
        pty: PtyChannel = await driver.open_pty(key.session_id, cols, rows)
    except NotImplementedError:
        await _refuse(websocket, "unsupported", "This sandbox driver has no interactive terminal.")
        return None
    except Exception as err:
        logger.warning("Could not open a terminal for %s: %s", key.session_id, err)
        await _refuse(websocket, "unavailable", "Could not open a terminal in the sandbox.")
        return None
    return await shells.add(key, pty)


class _TerminalBridge:
    """Pumps bytes between the browser and the shell until a side, the idle timer or lost access ends it.

    ``require_access`` raises ``HTTPException`` once the person may no longer use the shell.
    """

    def __init__(
        self,
        websocket: WebSocket,
        shell: Shell,
        output: Output,
        require_access: Callable[[], Awaitable[None]],
    ) -> None:
        self._websocket = websocket
        self._shell = shell
        self._output = output
        self._require_access = require_access
        self._last_input = time.monotonic()

    async def run(self) -> str:
        """Block until the viewing ends; returns why: exit, closed, API stopping, replaced, idle,
        access withdrawn or error."""
        incoming = asyncio.create_task(self._to_shell())
        tasks = {
            asyncio.create_task(self._to_client()): "",
            incoming: "",
            asyncio.create_task(self._idle_watchdog()): "idle",
            asyncio.create_task(until_withdrawn(self._require_access)): "access withdrawn",
        }
        try:
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            if any(finished.exception() is not None for finished in done):
                return "error"
            first = next(iter(done))
            reason = tasks[first] or str(first.result())
            if reason == "closed":
                await asyncio.wait({incoming}, timeout=DISCONNECT_NOTICE_SECONDS)
                if incoming.done() and incoming.exception() is None:
                    return incoming.result()
            return reason
        finally:
            # Shielded: when the server cancels this handler, anyio re-delivers the
            # cancellation on every await, which would abandon the pump tasks half-stopped.
            with anyio.CancelScope(shield=True):
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)

    async def _to_client(self) -> str:
        while True:
            data = await self._output.get()
            if data is None:
                return "replaced"
            if not data:
                return "error" if self._shell.failed else "exit"
            try:
                await self._websocket.send_bytes(data)
            except Exception:
                # The viewer is gone: the same as closing.
                return "closed"

    async def _to_shell(self) -> str:
        while True:
            message = await self._websocket.receive()
            if message["type"] == "websocket.disconnect":
                return STOPPING if message.get("code") == SERVICE_RESTART else "closed"
            self._last_input = time.monotonic()
            if message.get("bytes"):
                if len(message["bytes"]) > MAX_INPUT_CHUNK_BYTES:
                    raise ValueError("input frame too large")
                await self._shell.pty.write(message["bytes"])
            elif message.get("text"):
                await self._handle_control(message["text"])

    async def _handle_control(self, text: str) -> None:
        with contextlib.suppress(ValueError):
            control = json.loads(text)
            if control.get("type") == "resize":
                await self._shell.pty.resize(
                    max(10, min(500, int(control["cols"]))),
                    max(2, min(200, int(control["rows"]))),
                )
            elif control.get("type") == "ping":
                with contextlib.suppress(Exception):  # the disconnect is what is received next
                    await self._websocket.send_json({"type": "pong"})

    async def _idle_watchdog(self) -> None:
        """Returns once nobody typed for the limit and nothing runs in the shell."""
        limit = _idle_limit_seconds()
        since = self._last_input
        while True:
            await asyncio.sleep(max(0.0, since + limit - time.monotonic()))
            if self._last_input > since:
                since = self._last_input
            elif await self._shell.pty.busy():
                since = time.monotonic()
            elif self._last_input <= since:  # nothing was typed while looking
                return


@contextlib.asynccontextmanager
async def _kept_awake(driver: SandboxDriverProtocol, key: TerminalKey) -> AsyncIterator[None]:
    """Hold the sandbox while the terminal is open: the idle limit closes one nobody uses. The
    last hold is left to run out, so that a page that comes back finds its shell."""

    async def heartbeat() -> None:
        while True:
            driver.hold_awake(key.session_id, HOLD_SECONDS, reason=f"terminal:{key.terminal_id}")
            await asyncio.sleep(HOLD_HEARTBEAT_SECONDS)

    task = asyncio.create_task(heartbeat())
    try:
        yield
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task


async def _audit_terminal(
    audit: AuditService, caller: RequestContext, session_id: str, summary: str
) -> None:
    await audit.record(
        "tool_call",
        org_id=caller.org_id,
        actor_user_id=caller.user_id,
        session_id=session_id,
        tool_name="terminal",
        result_summary=summary,
    )


@router.websocket("/sessions/{session_id}/terminal")
async def session_terminal(
    websocket: WebSocket,
    session_id: str,
    token: str = Query(default=""),
    cols: int = Query(default=80, ge=10, le=500),
    rows: int = Query(default=24, ge=2, le=200),
    terminal_id: str = Query(default="", max_length=64, pattern="^[A-Za-z0-9_-]*$"),
) -> None:
    admitted = await _authorise(websocket, session_id, token)
    if admitted is None:
        return
    caller, record = admitted
    key = TerminalKey(session_id, caller.org_id, caller.user_id, terminal_id or uuid.uuid4().hex)
    shell = await _open_shell(websocket, caller, record, key, cols, rows)
    if shell is None:
        return

    async def still_allowed() -> None:
        await _require_shell_access(websocket, caller, token, session_id)

    replay, output = shell.attach()
    audit = AuditService(getattr(websocket.app.state, "db_manager", None))
    opened_at = time.monotonic()
    reason = "closed"
    try:
        await websocket.accept()
        await _audit_terminal(audit, caller, session_id, "opened an interactive terminal")
        if replay:
            await websocket.send_bytes(replay)
        bridge = _TerminalBridge(
            websocket,
            shell,
            output,
            still_allowed,
        )
        async with _kept_awake(websocket.app.state.sandbox_driver, key):
            reason = await bridge.run()
    finally:
        # The person did not close the terminal when the connection failed, even before it was
        # accepted: they may come back, if the client named its terminal.
        may_return = reason in ("closed", "error") and terminal_id
        keep = reconnect_seconds() if may_return else 0.0
        # The server may be cancelling this handler (shutdown, client gone); the shell must
        # still be closed and the close audited, so cleanup is shielded from that cancellation.
        with anyio.CancelScope(shield=True):
            await shells.release(key, shell, output, keep, stopping=reason == STOPPING)
            with contextlib.suppress(Exception):
                await websocket.send_json({"type": "exit", "reason": reason})
                await websocket.close()
            elapsed = int(time.monotonic() - opened_at)
            await _audit_terminal(
                audit, caller, session_id, f"closed the terminal ({reason}) after {elapsed}s"
            )
