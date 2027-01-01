"""The port sandboxes reach: the git gateway and nothing else of the API."""

import asyncio
import contextlib
import logging
import os
from collections.abc import Generator

import uvicorn
from starlette.responses import PlainTextResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from api.services.git_gateway_env import ROUTE_PREFIX

logger = logging.getLogger(__name__)

LISTENER_PORT_ENV = "MAJORDOME_GIT_LISTENER_PORT"
SHUTDOWN_SECONDS = 10


def git_only(app: ASGIApp) -> ASGIApp:
    async def serve(scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http" and scope["path"].startswith(f"{ROUTE_PREFIX}/"):
            await app(scope, receive, send)
        elif scope["type"] == "http":
            await PlainTextResponse("Not Found", status_code=404)(scope, receive, send)
        else:
            await send({"type": "websocket.close", "code": 1008})

    return serve


class _Listener(uvicorn.Server):
    @contextlib.contextmanager
    def capture_signals(self) -> Generator[None, None, None]:
        yield  # the process's signals stay with its main server


class GitListener:
    """Serves the git gateway on ``MAJORDOME_GIT_LISTENER_PORT``; nothing when it is unset."""

    def __init__(self, app: ASGIApp) -> None:
        self._app = app
        self._server: _Listener | None = None
        self._task: asyncio.Task[None] | None = None

    async def start(self) -> None:
        port = os.getenv(LISTENER_PORT_ENV, "").strip()
        if not port:
            return
        config = uvicorn.Config(
            git_only(self._app),
            host="0.0.0.0",
            port=int(port),
            lifespan="off",
            log_config=None,
            timeout_graceful_shutdown=SHUTDOWN_SECONDS,
        )
        self._server = _Listener(config)
        self._task = asyncio.create_task(self._server.serve())
        while not self._server.started:
            if self._task.done():
                raise RuntimeError(f"The git listener could not start on port {port}")
            await asyncio.sleep(0.01)
        logger.info("Git gateway listening for sandboxes on port %s", port)

    async def stop(self) -> None:
        if self._server is not None and self._task is not None:
            self._server.should_exit = True
            await self._task
