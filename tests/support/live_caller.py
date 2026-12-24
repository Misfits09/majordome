"""A program that opens a live mission run and talks to it over the real WebSocket route, in the
turns' own event loop (Starlette's test client would run the app in another one)."""

from __future__ import annotations

import asyncio
import contextlib
import json
from typing import Any

from fastapi import FastAPI


class LiveCaller:
    """One connection. It answers pings unless told not to, and keeps every other message."""

    def __init__(self, app: FastAPI, *, answers_pings: bool = True) -> None:
        self._app = app
        self._answers_pings = answers_pings
        self._to_app: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        self._inbox: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        self.received: list[dict[str, Any]] = []
        self.close_code: int | None = None
        self._to_app.put_nowait({"type": "websocket.connect"})
        self._served = asyncio.create_task(self._run())

    async def _run(self) -> None:
        scope = {
            "type": "websocket", "asgi": {"version": "3.0"}, "http_version": "1.1",
            "scheme": "ws", "path": "/v1/live/connect", "raw_path": b"/v1/live/connect",
            "query_string": b"", "root_path": "", "headers": [], "subprotocols": [],
            "client": ("203.0.113.9", 1234), "server": ("api", 80),
        }  # fmt: skip
        await self._app(scope, self._to_app.get, self._from_app)

    async def _from_app(self, message: dict[str, Any]) -> None:
        if message["type"] == "websocket.close":
            self.close_code = message.get("code", 1000)
            self._inbox.put_nowait({"type": "closed"})
        if message["type"] != "websocket.send":
            return
        frame = json.loads(message["text"])
        if frame["type"] == "ping":
            if self._answers_pings:
                self.send({"type": "pong", "id": frame["id"]})
            return
        self.received.append(frame)
        self._inbox.put_nowait(frame)

    def send(self, frame: dict[str, Any]) -> None:
        self._to_app.put_nowait({"type": "websocket.receive", "text": json.dumps(frame)})

    async def next(self, kind: str, seconds: float = 8.0) -> dict[str, Any]:
        """The next message of this type; what comes before it stays in ``received``."""
        async with asyncio.timeout(seconds):
            while True:
                frame = await self._inbox.get()
                if frame["type"] == kind:
                    return frame
                assert frame["type"] != "closed", f"closed ({self.close_code}): {self.received}"

    async def start(self, ticket: str) -> dict[str, Any]:
        self.send({"type": "start", "ticket": ticket})
        return await self.next("started")

    async def resume(self, token: str) -> dict[str, Any]:
        self.send({"type": "resume", "resume_token": token})
        return await self.next("resumed")

    async def leave(self) -> None:
        """The network goes away."""
        self._to_app.put_nowait({"type": "websocket.disconnect", "code": 1006})
        with contextlib.suppress(asyncio.CancelledError):
            await asyncio.wait_for(self._served, 10)
