"""A cockpit tab on a session's socket, in the test's own event loop: the real ``SessionSocket``
over an in-process connection, so it can sit beside a turn the test runs."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Callable, Mapping
from contextlib import asynccontextmanager
from typing import Any

from api.db.session import current_tenant_org_id
from api.sockets.session_socket import SessionSocket
from fastapi import WebSocket

Frame = dict[str, Any]


class LiveTab:
    def __init__(self) -> None:
        self.received: list[Frame] = []
        self.accepted = False
        self.closed: tuple[int, str] | None = None
        self._to_server: asyncio.Queue[Frame] = asyncio.Queue()
        self._changed = asyncio.Event()

    async def _receive(self) -> Any:
        return await self._to_server.get()

    async def _send(self, message: Any) -> None:
        if message["type"] == "websocket.accept":
            self.accepted = True
        elif message["type"] == "websocket.close":
            self.closed = (int(message.get("code", 1000)), str(message.get("reason") or ""))
        else:
            self.received.append(json.loads(message["text"]))
        self._changed.set()

    def send(self, **frame: Any) -> None:
        self._to_server.put_nowait({"type": "websocket.receive", "text": json.dumps(frame)})

    async def until(self, wanted: Callable[[Frame], bool], seconds: float = 10) -> Frame:
        """The first frame received (already, or from now on) that is ``wanted``."""

        async def look() -> Frame:
            while True:
                self._changed.clear()
                for frame in self.received:
                    if wanted(frame):
                        return frame
                await self._changed.wait()

        try:
            return await asyncio.wait_for(look(), seconds)
        except TimeoutError:
            heard = [f.get("event_type") or f.get("type") for f in self.received]
            raise AssertionError(
                f"not received; what was: {heard}, closed: {self.closed}"
            ) from None

    async def event(self, event_type: str, **fields: Any) -> Frame:
        found = await self.until(
            lambda f: (
                f.get("event_type") == event_type
                and all(f["payload"].get(k) == v for k, v in fields.items())
            )
        )
        return dict(found["payload"])

    async def snapshot(self) -> Frame:
        return await self.until(lambda f: f.get("type") == "sync")


@asynccontextmanager
async def live_tab(app: Any, session_id: str, headers: Mapping[str, str]) -> AsyncIterator[LiveTab]:
    tab = LiveTab()
    tab._to_server.put_nowait({"type": "websocket.connect"})
    scope = {
        "type": "websocket",
        "path": f"/v1/sessions/{session_id}/ws",
        "query_string": b"",
        "headers": [(k.lower().encode(), v.encode()) for k, v in headers.items()],
        "client": ("127.0.0.1", 1),
        "server": ("test", 80),
        "scheme": "ws",
        "subprotocols": [],
        "app": app,
    }

    async def serve() -> None:
        current_tenant_org_id.set(None)
        await SessionSocket(WebSocket(scope, tab._receive, tab._send), session_id).serve()

    serving = asyncio.create_task(serve())
    try:
        yield tab
    finally:
        tab._to_server.put_nowait({"type": "websocket.disconnect", "code": 1000})
        await asyncio.wait_for(serving, 10)
