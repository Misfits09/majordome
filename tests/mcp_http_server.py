"""A local MCP server over real HTTP, for tests that need the whole client transport."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator, Callable
from typing import Any

import httpx2
import pytest
import uvicorn
from api.services import mcp_runtime
from mcp.server.mcpserver import MCPServer


def allow_local_servers(monkeypatch: pytest.MonkeyPatch) -> None:
    """The platform refuses private addresses; a test's server is on this machine."""

    async def public(_url: str) -> None:
        return None

    def unpinned(client: httpx2.AsyncClient) -> httpx2.AsyncClient:
        return client

    monkeypatch.setattr(mcp_runtime, "resolve_public_target", public)
    monkeypatch.setattr(mcp_runtime, "pin_public", unpinned)


@contextlib.asynccontextmanager
async def serve(
    server: MCPServer, accepts: Callable[[str], bool] | None = None
) -> AsyncIterator[str]:
    """The URL of ``server``; ``accepts`` judges each request's Authorization header."""
    app = server.streamable_http_app()

    async def guarded(scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] == "http" and accepts is not None:
            given = dict(scope["headers"]).get(b"authorization", b"").decode()
            if not accepts(given):
                await send({"type": "http.response.start", "status": 401, "headers": []})
                await send({"type": "http.response.body", "body": b""})
                return
        await app(scope, receive, send)

    running = uvicorn.Server(
        uvicorn.Config(guarded, host="127.0.0.1", port=0, log_level="critical", ws="none")
    )
    task = asyncio.create_task(running.serve())
    try:
        while not running.started:  # noqa: ASYNC110 - uvicorn has no event for it
            await asyncio.sleep(0.01)
        port = running.servers[0].sockets[0].getsockname()[1]
        yield f"http://127.0.0.1:{port}/mcp"
    finally:
        running.should_exit = True
        running.force_exit = True
        await task
