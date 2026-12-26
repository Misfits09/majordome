"""The WebSocket of a live mission run's caller (``specifications.interfaces.live``).

The first message proves who connects: a ticket starts the run, a resume token takes it over. From
then on four tasks share the connection: one reads the caller, one pings it, one forwards what the
agent is doing, and one mirrors the run's stored state (calls to answer, calls withdrawn, the end).
The last reads the records at every wake-up instead of trusting messages, so it says the same thing
whichever replica runs the turn. The first task to finish closes the connection.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import uuid
from typing import Any

from fastapi import WebSocket, WebSocketDisconnect

from api.db.session import current_tenant_org_id
from api.services.live import lifecycle
from api.services.live.frames import (
    Cancel,
    CredentialsUpdate,
    FrameError,
    Message,
    Pong,
    Resume,
    Start,
    ToolResult,
    read_frame,
    read_hello,
)
from api.services.live.lifecycle import LiveError
from api.services.live.records import LiveCall, LiveCallStore, LiveRun, LiveRunStore
from api.services.live.tools import answer_text
from api.services.live.wake import wake_of
from api.services.metrics import websocket_connection_closed, websocket_connection_opened
from api.services.mission_control import cancel_run
from api.services.mission_credentials import seal_given
from api.services.mission_delivery import mission_store
from api.services.mission_records import RunStore
from api.services.missions import MissionError
from api.services.run_credentials import RunCredentialStore
from specifications.interfaces.events import EventType, SessionEvent
from specifications.interfaces.live import (
    CLOSE_BAD_HELLO,
    CLOSE_DRAINING,
    CLOSE_FELL_BEHIND,
    CLOSE_REFUSED,
    CLOSE_REPLACED,
    CLOSE_TOO_LARGE,
    CLOSE_UNANSWERED,
    MAX_CALLER_FRAME_CHARS,
    ErrorMessage,
    EventMessage,
    RunCompletedMessage,
    ServerMessage,
    StartedMessage,
)

logger = logging.getLogger(__name__)

HELLO_TIMEOUT_SECONDS = 10.0
# A peer that is gone does not answer the closing handshake either.
CLOSE_TIMEOUT_SECONDS = 5.0


class _Closed(Exception):
    """The connection is over, for the reason its caller is given."""

    def __init__(self, code: int, reason: str = "") -> None:
        super().__init__(reason)
        self.code = code
        self.reason = reason


class LiveSocket:
    def __init__(self, websocket: WebSocket) -> None:
        self._ws = websocket
        self._app = websocket.app
        self._db = getattr(websocket.app.state, "db_manager", None)
        self._connection_id = f"conn_{uuid.uuid4().hex}"
        self._sending = asyncio.Lock()
        self._sent: set[str] = set()
        self._redelivering = False
        self._unanswered = 0
        self._acknowledged = False

    async def serve(self) -> None:
        await self._ws.accept()
        websocket_connection_opened()
        try:
            await self._serve()
        except _Closed as end:
            await self._close(end.code, end.reason)
        except (WebSocketDisconnect, RuntimeError):
            logger.debug("Live caller disconnected (%s)", self._connection_id)
        finally:
            websocket_connection_closed()

    async def _serve(self) -> None:
        if getattr(self._app.state, "draining", False):
            raise _Closed(CLOSE_DRAINING, "server draining")
        run, resume_token, resumed = await self._hello()
        tenant = current_tenant_org_id.set(run.org_id)
        try:
            if run.state == "over":
                await self._completed(run)
            await self._send(self._welcome(run, resume_token, resumed))
            self._redelivering = resumed
            await self._work(run)
        finally:
            # Shielded: the server closing must not leave the run without its grace period.
            await asyncio.shield(lifecycle.disconnected(self._app, run, self._connection_id))
            current_tenant_org_id.reset(tenant)

    async def _hello(self) -> tuple[LiveRun, str, bool]:
        try:
            raw = await asyncio.wait_for(self._ws.receive_text(), HELLO_TIMEOUT_SECONDS)
            hello = read_hello(raw)
        except (TimeoutError, KeyError) as err:
            raise _Closed(CLOSE_BAD_HELLO, "Send a start or resume message first.") from err
        except FrameError as err:
            raise _Closed(CLOSE_BAD_HELLO, str(err)) from err
        try:
            return *await self._admit(hello), isinstance(hello, Resume)
        except LiveError as err:
            raise _Closed(CLOSE_REFUSED, str(err)) from err

    async def _admit(self, hello: Start | Resume) -> tuple[LiveRun, str]:
        token = hello.ticket if isinstance(hello, Start) else hello.resume_token
        tenant = current_tenant_org_id.set(lifecycle.read_token(token)[0])
        try:
            if isinstance(hello, Start):
                return await lifecycle.start(self._app, token, self._connection_id)
            return await lifecycle.resume(self._app, token, self._connection_id)
        finally:
            current_tenant_org_id.reset(tenant)

    @staticmethod
    def _welcome(run: LiveRun, resume_token: str, resumed: bool) -> StartedMessage:
        welcome: StartedMessage = {
            "type": "resumed" if resumed else "started",
            "run_id": run.run_id,
            "resume_token": resume_token,
            "ping_seconds": run.options.ping_seconds,
            "grace_seconds": run.options.grace_seconds,
            "resume_seconds": run.options.resume_minutes * 60,
        }
        if run.caller_user_id:
            welcome["session_id"] = run.session_id
        return welcome

    async def _work(self, run: LiveRun) -> None:
        tasks = [
            asyncio.create_task(part)
            for part in (self._read(run), self._ping(run), self._progress(run), self._mirror(run))
        ]
        try:
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                task.result()
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    # -- what the caller is sent ---------------------------------------------------------------

    async def _send(self, message: ServerMessage) -> None:
        async with self._sending:
            await self._ws.send_json(message)

    async def _refuse(self, message: str, call_id: str = "") -> None:
        error: ErrorMessage = {"type": "error", "message": message}
        if call_id:
            error["call_id"] = call_id
        await self._send(error)

    async def _close(self, code: int, reason: str) -> None:
        with contextlib.suppress(Exception):
            async with asyncio.timeout(CLOSE_TIMEOUT_SECONDS):
                if code != 1000 and reason:
                    await self._refuse(reason)
                # A close reason holds at most 123 bytes.
                await self._ws.close(
                    code=code, reason=reason.encode()[:120].decode("utf-8", "ignore")
                )

    async def _ping(self, run: LiveRun) -> None:
        number = 0
        while True:
            if self._unanswered > run.options.allowed_misses:
                raise _Closed(CLOSE_UNANSWERED, "The pings were not answered.")
            number += 1
            self._unanswered += 1
            await self._send({"type": "ping", "id": number})
            await asyncio.sleep(run.options.ping_seconds)

    async def _progress(self, run: LiveRun) -> None:
        bus = self._app.state.event_bus
        await bus.attach(run.session_id)
        queue, close_queue = bus.open_queue(run.session_id)
        try:
            while True:
                received = await queue.get()
                if queue.overflowed:
                    raise _Closed(CLOSE_FELL_BEHIND, "You fell behind the run's events: resume it.")
                event = _shown(received, run.options.events == "messages")
                if event is not None:
                    await self._send(event)
        finally:
            close_queue()

    async def _mirror(self, run: LiveRun) -> None:
        async with wake_of(self._app.state.event_bus).waiting(run.run_id) as waiter:
            while True:
                now = await LiveRunStore(self._db).get(run.org_id, run.run_id)
                if now is None or now.state == "over":
                    await self._completed(run)
                    return
                if now.connection_id != self._connection_id:
                    raise _Closed(CLOSE_REPLACED, "Another connection resumed this run.")
                if now.state != "connected":
                    raise _Closed(CLOSE_UNANSWERED, "The run was paused.")
                await self._deliver(run)
                await waiter.next()

    async def _deliver(self, run: LiveRun) -> None:
        """Send the calls the caller has not been sent, and withdraw those it was sent that are
        not waited for any more."""
        waiting = await LiveCallStore(self._db).open_of(run.org_id, run.run_id)
        for call in waiting:
            if call.id not in self._sent:
                self._sent.add(call.id)
                await self._send(_asked(call, self._redelivering))
        self._redelivering = False
        for call_id in self._sent - {call.id for call in waiting}:
            self._sent.discard(call_id)
            settled = await LiveCallStore(self._db).get(run.org_id, call_id)
            if settled is not None and settled.kind == "tool" and settled.state == "cancelled":
                await self._send({"type": "tool.cancel", "call_id": call_id})

    async def _completed(self, run: LiveRun) -> None:
        found = await RunStore(self._db).get(run.org_id, run.run_id)
        if found is not None:
            ended = found[0]
            message: RunCompletedMessage = {
                "type": "run.completed",
                "run_id": run.run_id,
                "status": ended.status,
                "result": ended.result,
                "error_kind": ended.error_kind,
            }
            if run.caller_user_id:
                message["error"] = ended.error
            await self._send(message)
        raise _Closed(1000, "The run is over.")

    # -- what the caller sends -----------------------------------------------------------------

    async def _read(self, run: LiveRun) -> None:
        while True:
            try:
                raw = await self._ws.receive_text()
            except KeyError as err:
                raise _Closed(CLOSE_BAD_HELLO, "Messages are JSON text.") from err
            if len(raw) > MAX_CALLER_FRAME_CHARS:
                raise _Closed(
                    CLOSE_TOO_LARGE, f"A message is over {MAX_CALLER_FRAME_CHARS:,} characters."
                )
            try:
                frame = read_frame(raw)
            except FrameError as err:
                await self._refuse(str(err))
                continue
            match frame:
                case Pong():
                    await self._on_pong(run)
                case ToolResult():
                    await self._on_result(run, frame)
                case CredentialsUpdate():
                    await self._on_credentials(run, frame)
                case Message():
                    if not await lifecycle.tell(self._app, run, frame.text):
                        await self._refuse("The run is over.")
                case Cancel():
                    await self._on_cancel(run)

    async def _on_pong(self, run: LiveRun) -> None:
        self._unanswered = 0
        if not self._acknowledged:
            # Messages arrive in order: whoever answers a ping was given the resume token.
            self._acknowledged = True
            await lifecycle.acknowledge(self._app, run, self._connection_id)
        await LiveRunStore(self._db).seen(run.org_id, run.run_id)

    async def _on_result(self, run: LiveRun, frame: ToolResult) -> None:
        taken = await LiveCallStore(self._db).settle(
            run.org_id,
            run.run_id,
            [frame.call_id],
            "answered",
            kind="tool",
            output=answer_text(frame.output),
            is_error=frame.is_error,
        )
        if taken:
            await wake_of(self._app.state.event_bus).changed(run.run_id)
        else:
            await self._refuse("This call is not waiting for a result.", frame.call_id)

    async def _on_credentials(self, run: LiveRun, frame: CredentialsUpdate) -> None:
        mission = await mission_store(self._app).get(run.org_id, run.mission_id)
        if mission is None:
            return
        try:
            sealed = await seal_given(self._db, mission, frame.credentials, update=True)
        except MissionError as err:
            await self._refuse(str(err))
            return
        store = RunCredentialStore(self._db)
        kept = await store.get(run.org_id, run.run_id)
        await store.put(run.org_id, mission.id, run.run_id, {**kept, **sealed})
        calls = LiveCallStore(self._db)
        asked = [
            call.id
            for call in await calls.open_of(run.org_id, run.run_id)
            if call.kind == "credentials" and call.name in sealed
        ]
        if asked and await calls.settle(run.org_id, run.run_id, asked, "answered"):
            await wake_of(self._app.state.event_bus).changed(run.run_id)

    async def _on_cancel(self, run: LiveRun) -> None:
        mission = await mission_store(self._app).get(run.org_id, run.mission_id)
        if mission is not None:
            await cancel_run(self._app, mission, run.run_id, "Cancelled by its caller.")


def _asked(call: LiveCall, redelivered: bool) -> ServerMessage:
    if call.kind == "credentials":
        return {
            "type": "credentials.rejected",
            "server_id": call.name,
            "server": str(call.arguments.get("server") or ""),
        }
    return {
        "type": "tool.call",
        "call_id": call.id,
        "name": call.name,
        "arguments": call.arguments,
        "redelivered": redelivered,
    }


def _shown(event: SessionEvent, messages: bool) -> EventMessage | None:
    """What a caller is told of the session: never a tool's arguments, output or an error."""
    payload: dict[str, Any] = event.payload
    if event.event_type is EventType.STATUS_CHANGED and payload.get("status") == "running":
        text = str(payload.get("message") or "")
        return {"type": "event", "kind": "status", "text": text} if text else None
    if messages and event.event_type is EventType.TOKEN:
        return {"type": "event", "kind": "text", "text": str(payload.get("delta") or "")}
    return None
