"""Reading what a server a person named sends back, without trusting its size.

Answers are asked for uncompressed and a compressed one is refused, so the bytes counted are the
bytes held: a few hundred kilobytes of gzip would otherwise expand into gigabytes.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable

import httpx2

# Discovery, registration and token answers are small JSON documents.
MAX_OAUTH_ANSWER_BYTES = 256 * 1024
# One MCP message, the same bound as a command server's line.
MAX_MCP_MESSAGE_BYTES = 8 * 1024 * 1024
OAUTH_DEADLINE_SECONDS = 20.0

_UNBOUNDED_BY_THE_HEADERS = ("content-encoding", "content-length", "transfer-encoding")


class AnswerTooLarge(httpx2.HTTPError):
    """The server sent more than the platform reads, or compressed it."""


def _refuse_compressed(response: httpx2.Response) -> None:
    if response.headers.get("content-encoding", "identity").strip().lower() != "identity":
        raise AnswerTooLarge("The server sent a compressed answer, which is not accepted.")


async def read_bounded(
    client: httpx2.AsyncClient,
    request: httpx2.Request,
    *,
    max_bytes: int = MAX_OAUTH_ANSWER_BYTES,
    deadline_seconds: float = OAUTH_DEADLINE_SECONDS,
) -> httpx2.Response:
    """Send ``request`` and return its whole answer, within ``max_bytes`` and one deadline (the
    client's timeout bounds each read only, so a trickling server would never end)."""
    request.headers["accept-encoding"] = "identity"
    body = bytearray()
    try:
        async with asyncio.timeout(deadline_seconds):
            response = await client.send(request, stream=True)
            try:
                _refuse_compressed(response)
                # Identity only, so these are the bytes as received.
                async for chunk in response.aiter_bytes():
                    body += chunk
                    if len(body) > max_bytes:
                        raise AnswerTooLarge(
                            f"The server's answer is larger than {max_bytes // 1024} KB."
                        )
            finally:
                await response.aclose()
    except TimeoutError as err:
        raise AnswerTooLarge(
            f"The server's answer did not end within {deadline_seconds:g}s."
        ) from err
    headers = [
        (name, value)
        for name, value in response.headers.multi_items()
        if name.lower() not in _UNBOUNDED_BY_THE_HEADERS
    ]
    return httpx2.Response(
        response.status_code, headers=headers, content=bytes(body), request=request
    )


class _BoundedStream(httpx2.AsyncByteStream):
    """A response body that fails past ``max_bytes``."""

    def __init__(self, stream: httpx2.AsyncByteStream, max_bytes: int) -> None:
        self._stream, self._max_bytes = stream, max_bytes

    async def __aiter__(self) -> AsyncIterator[bytes]:
        held = 0
        async for chunk in self._stream:
            held += len(chunk)
            if held > self._max_bytes:
                raise AnswerTooLarge(
                    "The MCP server sent a message larger than the platform reads."
                )
            yield chunk

    async def aclose(self) -> None:
        await self._stream.aclose()


def bound_answers(*streaming_methods: str) -> Callable[[httpx2.Response], Awaitable[None]]:
    """A response event hook (the body is not read yet) for a session with an MCP server.

    ``streaming_methods`` are those whose successful event stream the transport consumes event by
    event: it lives as long as the session and the SDK bounds each event. The SDK reads any other
    answer whole, a redirect or an error that calls itself an event stream included.
    """

    async def bound(response: httpx2.Response) -> None:
        _refuse_compressed(response)
        media_type = response.headers.get("content-type", "").partition(";")[0].strip().lower()
        if (
            response.is_success
            and response.request.method in streaming_methods
            and media_type == "text/event-stream"
        ):
            return
        assert isinstance(response.stream, httpx2.AsyncByteStream)
        response.stream = _BoundedStream(response.stream, MAX_MCP_MESSAGE_BYTES)

    return bound
