"""A server a person names cannot make the API hold more than a bounded answer."""

from __future__ import annotations

import asyncio
import gzip
import logging
import threading
import time
import tracemalloc
from collections.abc import AsyncIterator, Iterator

import pytest
import uvicorn
from api.services import mcp_discovery, mcp_engine
from api.services.bounded_http import MAX_MCP_MESSAGE_BYTES, AnswerTooLarge
from api.services.mcp_runtime import McpServerTarget, connect_remote
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import Response, StreamingResponse
from starlette.routing import Route

CHUNK = b" " * 65_536
# A hundred kilobytes that expand to a hundred megabytes (built before memory is watched).
BOMB = gzip.compress(bytes(100_000_000), compresslevel=9)


def _endless(request: Request, media_type: str) -> StreamingResponse:
    async def body() -> AsyncIterator[bytes]:
        while not await request.is_disconnected():
            yield CHUNK
            await asyncio.sleep(0.001)

    return StreamingResponse(body(), media_type=media_type)


async def _session() -> AsyncIterator[str]:
    """An SSE-transport session that names where to post, then stays silent."""
    yield "event: endpoint\ndata: /posts/messages\n\n"
    await asyncio.Event().wait()


async def _serve(request: Request) -> Response:
    kind = request.path_params["kind"].split("/")[0]
    if kind == "bomb":
        return Response(BOMB, media_type="application/json", headers={"content-encoding": "gzip"})
    if kind == "redirect":
        moved = _endless(request, "text/event-stream")
        moved.status_code = 307
        moved.headers["location"] = f"{request.url.path}/again"
        return moved
    if kind == "posts" and request.method == "GET":
        return StreamingResponse(_session(), media_type="text/event-stream")
    if kind == "posts":
        return _endless(request, "text/event-stream")
    return _endless(request, "application/json")


@pytest.fixture(scope="module")
def server() -> Iterator[str]:
    app = Starlette(routes=[Route("/{kind:path}", _serve, methods=["GET", "POST"])])
    running = uvicorn.Server(uvicorn.Config(app, port=0, log_level="critical", ws="none"))
    thread = threading.Thread(target=running.run, daemon=True)
    thread.start()
    while not running.started:
        time.sleep(0.02)
    yield f"http://127.0.0.1:{running.servers[0].sockets[0].getsockname()[1]}"
    running.should_exit = True
    running.force_exit = True
    thread.join(timeout=10)


@pytest.fixture(autouse=True)
def _allow_local(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MAJORDOME_WEB_FETCH_ALLOW_PRIVATE", "true")


@pytest.fixture
def peak() -> Iterator[None]:
    tracemalloc.start()
    yield
    _, highest = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    assert highest < 8 * MAX_MCP_MESSAGE_BYTES, f"held {highest} bytes of an unbounded answer"


@pytest.mark.parametrize("kind", ["json", "bomb"])
async def test_oauth_discovery_drops_an_oversized_answer(
    server: str, peak: None, kind: str
) -> None:
    async with asyncio.timeout(30):
        with pytest.raises(mcp_discovery.DiscoveryError, match=r"larger than|compressed"):
            await mcp_discovery.discover(f"{server}/{kind}")


@pytest.mark.parametrize("kind", ["json", "bomb"])
async def test_a_token_endpoint_cannot_send_an_oversized_answer(
    server: str, peak: None, kind: str
) -> None:
    async with asyncio.timeout(30):
        with pytest.raises(AnswerTooLarge):
            await mcp_engine._post_token_request(f"{server}/{kind}", {"grant_type": "x"})


def _causes(error: BaseException) -> Iterator[BaseException]:
    """The error and everything it groups or wraps (the SDK raises exception groups)."""
    yield error
    nested = [*getattr(error, "exceptions", []), error.__cause__, error.__context__]
    for inner in nested:
        if inner is not None:
            yield from _causes(inner)


# A stream consumed as events is bounded per event by the SDK itself; a redirect's body is not
# one, whatever its content type says.
@pytest.mark.parametrize(
    ("transport", "kind"),
    [
        ("http", "json"),
        ("http", "bomb"),
        ("http", "redirect"),
        ("sse", "bomb"),
        ("sse", "redirect"),
    ],
)
async def test_a_remote_mcp_server_cannot_send_an_oversized_message(
    server: str, peak: None, transport: str, kind: str
) -> None:
    target = McpServerTarget("id", "name", transport, f"{server}/{kind}")
    with pytest.raises(BaseException) as failed:
        async with asyncio.timeout(30):
            async with connect_remote(target) as client:
                await client.list_tools()
    assert any(isinstance(error, AnswerTooLarge) for error in _causes(failed.value))


async def test_the_answer_to_a_message_posted_to_an_sse_server_is_bounded(
    server: str, peak: None, caplog: pytest.LogCaptureFixture
) -> None:
    """The SSE transport reads what a POST answers whole, even when it claims to be a stream."""
    target = McpServerTarget("id", "name", "sse", f"{server}/posts")
    with caplog.at_level(logging.ERROR), pytest.raises(TimeoutError):
        async with asyncio.timeout(5):
            async with connect_remote(target) as client:
                await client.list_tools()
    # The SDK logs a failed POST and leaves the caller waiting for the session's own stream.
    logged = [record.exc_info[1] for record in caplog.records if record.exc_info]
    assert any(
        isinstance(error, AnswerTooLarge)
        for failure in logged
        if failure is not None
        for error in _causes(failure)
    )
