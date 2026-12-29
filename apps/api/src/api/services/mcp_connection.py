"""One open connection to an MCP server, and what the server sends while it is used."""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import json
import logging
from collections.abc import AsyncIterator, Callable
from contextlib import AbstractAsyncContextManager
from typing import Any

import httpx2
from mcp import Client
from mcp.shared.exceptions import MCPError
from mcp_types import METHOD_NOT_FOUND, ToolListChangedNotification
from mcp_types.version import MODERN_PROTOCOL_VERSIONS

logger = logging.getLogger(__name__)

# A kept connection is asked whether it still works before a call goes out on it, so a call is
# never lost to one that died in the meantime.
ALIVE_TIMEOUT_SECONDS = 5.0
CLOSE_TIMEOUT_SECONDS = 5.0

# What the platform answers a server with, given to whichever connector opens the client.
_client_options: contextvars.ContextVar[dict[str, Any]] = contextvars.ContextVar(
    "mcp_client_options"
)


def client_options() -> dict[str, Any]:
    """The callbacks the ``Client`` being opened must be given."""
    return _client_options.get({})


# The calls of one server that were refused with HTTP 401: (tool, arguments).
Refusals = list[tuple[str, str]]


def call_signature(tool: str, arguments: Any) -> tuple[str, str]:
    return tool, json.dumps(arguments or {}, sort_keys=True, default=str)


def _tool_call_of(request: httpx2.Request) -> tuple[str, str] | None:
    try:
        body = json.loads(request.content)
    except (ValueError, httpx2.RequestNotRead):
        return None
    if not isinstance(body, dict) or body.get("method") != "tools/call":
        return None
    params = body.get("params") or {}
    return call_signature(str(params.get("name")), params.get("arguments"))


def refusal_hook(refusals: Refusals, *, raises: bool = True) -> Callable[..., Any]:
    """Notes what a server refused for want of a valid token.

    mcp 2.2 turns every HTTP error into a bare JSON-RPC -32603, losing the 401 that tells a
    refused token (renew it, or sign in again) apart from a broken server. A refused tool call is
    noted, so it fails alone: raising would end the connection, and the other calls on it would
    not know whether they ran. Anything else raises the 401 itself.
    """

    async def note(response: httpx2.Response) -> None:
        if response.status_code != 401:
            return
        if (call := _tool_call_of(response.request)) is not None:
            refusals.append(call)
        elif raises:
            response.raise_for_status()

    return note


class Connection:
    """A client kept open by a task of its own, so it is closed by the task that opened it."""

    def __init__(
        self,
        open_client: Callable[[], AbstractAsyncContextManager[Client]],
        *,
        elicitation: Any = None,
        on_tools_changed: Callable[[], None] | None = None,
    ) -> None:
        self._open_client = open_client
        self._elicitation = elicitation
        self._on_tools_changed = on_tools_changed
        self._done = asyncio.Event()
        self._ready: asyncio.Future[Client] = asyncio.get_running_loop().create_future()
        self._task: asyncio.Task[None] | None = None
        # Calls running on it now; a retired connection is closed by the last one.
        self.in_flight = 0
        self.used = False
        self.retired = False

    async def open_client(self) -> Client:
        """The client of a connection already open."""
        return await asyncio.shield(self._ready)

    async def open(self) -> Client:
        token = _client_options.set(self._options())
        try:
            self._task = asyncio.create_task(self._hold())
        finally:
            _client_options.reset(token)
        try:
            return await asyncio.shield(self._ready)
        except BaseException:
            await self.close()
            raise

    def _options(self) -> dict[str, Any]:
        options: dict[str, Any] = {}
        if self._elicitation is not None:
            options["elicitation_callback"] = self._elicitation
        if self._on_tools_changed is not None:
            options["message_handler"] = self._message
        return options

    async def _message(self, message: Any) -> None:
        if isinstance(message, ToolListChangedNotification) and self._on_tools_changed:
            self._on_tools_changed()

    async def _hold(self) -> None:
        try:
            async with self._open_client() as client:
                async with self._watching(client):
                    self._ready.set_result(client)
                    await self._done.wait()
        except BaseException as err:
            # A transport that dies ends this task; the calls on it report their own error.
            if not self._ready.done():
                self._ready.set_exception(err)
            elif not isinstance(err, asyncio.CancelledError):
                logger.debug("MCP connection ended: %s", err)

    @contextlib.asynccontextmanager
    async def _watching(self, client: Client) -> AsyncIterator[None]:
        """From protocol 2026-07-28 a change of the tool list is only said to who listens."""
        capabilities = getattr(client, "server_capabilities", None)
        listens = (
            self._on_tools_changed is not None
            and getattr(client, "protocol_version", None) in MODERN_PROTOCOL_VERSIONS
            and bool(getattr(getattr(capabilities, "tools", None), "list_changed", False))
        )
        watcher = asyncio.create_task(self._listen(client)) if listens else None
        try:
            yield
        finally:
            if watcher is not None:
                watcher.cancel()
                with contextlib.suppress(BaseException):
                    await watcher

    async def _listen(self, client: Client) -> None:
        try:
            async with client.listen(tools_list_changed=True) as subscription:
                async for _ in subscription:
                    if self._on_tools_changed:
                        self._on_tools_changed()
        except Exception as err:
            logger.debug("MCP server takes no subscription: %s", err)

    async def alive(self, client: Client) -> bool:
        """Whether the kept connection still answers, asked only when no call is using it."""
        if self._task is None or self._task.done():
            return False
        if self.in_flight or not self.used:
            return True
        try:
            async with asyncio.timeout(ALIVE_TIMEOUT_SECONDS):
                if getattr(client, "protocol_version", None) in MODERN_PROTOCOL_VERSIONS:
                    await client.list_tools(cache_mode="bypass")
                elif hasattr(client, "send_ping"):
                    await client.send_ping()
        except MCPError as err:
            return bool(err.code == METHOD_NOT_FOUND)
        except Exception:
            return False
        return True

    async def close(self) -> None:
        self._done.set()
        if self._task is None:
            return
        done, _ = await asyncio.wait({self._task}, timeout=CLOSE_TIMEOUT_SECONDS)
        if not done:
            self._task.cancel()
            await asyncio.wait({self._task}, timeout=CLOSE_TIMEOUT_SECONDS)
        if self._ready.done() and not self._ready.cancelled():
            self._ready.exception()  # seen: nobody may be left waiting for it
        else:
            self._ready.cancel()
