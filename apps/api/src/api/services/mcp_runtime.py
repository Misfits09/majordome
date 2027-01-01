"""Run MCP server tools as agent tools.

A turn borrows the tools of the MCP servers its caller may use - the organization's and the
member's own - namespaced ``mcp__<server>__<tool>``. Connections are opened per call with the
official ``mcp`` client; the tool list is cached briefly so a turn does not reconnect just to
advertise tools. A command server is offered from the tool schemas stored when it was probed,
so its process starts on the turn's first call, never just to advertise tools.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import re
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass, field, replace
from typing import Any

import httpx2
from agent_core.context import ExecutionContext, current_execution_ctx
from agent_core.guidance import server_guidance
from agent_core.tool_slot import ToolSlot, current_tool_slot
from agent_core.tools.live_output import LiveOutput, current_live_output
from agent_core.tools.safe_http import UnsafeURLError, pin_public, resolve_public_target
from config_engine.crypto import CredentialCipher
from mcp import Client
from mcp.client.sse import sse_client
from mcp.client.streamable_http import streamable_http_client
from mcp.shared._httpx_utils import create_mcp_http_client
from mcp.shared.exceptions import MCPError
from mcp_types import (
    INVALID_PARAMS,
    INVALID_REQUEST,
    METHOD_NOT_FOUND,
    PARSE_ERROR,
    ElicitResult,
)

from api.services.bounded_http import bound_answers
from api.services.mcp_connection import (
    Connection,
    Refusals,
    call_signature,
    client_options,
    refusal_hook,
)
from api.services.mcp_content import (
    FEATURE_TOOLS,
    MAX_RESULT_CHARS,
    Binary,
    deliver,
    render_result,
    use_feature,
)
from api.services.mcp_elicitation import answer_elicitation
from api.services.mcp_listing import (
    MAX_DESCRIPTION_CHARS,
    MAX_LISTED_TOOLS,
    WORDS_ONLY,
    ListedTool,
    bounded_slug,
    bounded_text,
    exact_names_first,
    hints_of,
    list_all_tools,
    listed_tool,
    offered_features,
    sdk_tool,
    tool_name,
)
from specifications.interfaces.agent import ServerGuidance
from specifications.interfaces.live import CALLER_SLUG
from specifications.interfaces.llm import ToolDefinition

__all__ = ["MAX_RESULT_CHARS", "render_result"]

logger = logging.getLogger(__name__)

TOOL_NAME_PREFIX = "mcp"
SEPARATOR = "__"
LIST_TIMEOUT_SECONDS = 8.0
# Without an answer or a progress report for this long, a call is given up.
CALL_TIMEOUT_SECONDS = 120.0
MAX_ERROR_CHARS = 1_000
# The server answered that it did not take the request at all.
_NOT_TAKEN = (PARSE_ERROR, INVALID_REQUEST, METHOD_NOT_FOUND, INVALID_PARAMS)
CACHE_TTL_SECONDS = 300.0
# A tool's input schema is stored with the server (so a command server is offered without
# starting it) up to this size; a larger one is listed live.
MAX_STORED_SCHEMA_CHARS = 32_000
# The MCP runner refuses a process past its per-organization limit and asks to retry shortly:
# a call waits these delays (seconds) for a slot before it reports the runner as full.
CAPACITY_RETRY_DELAYS = (2.0, 4.0, 8.0)
REMOTE_TRANSPORTS = {"http", "sse"}
STDIO = "stdio"


@dataclass(frozen=True)
class McpServerTarget:
    """What is needed to reach one MCP server (secrets are decrypted per turn, never stored)."""

    server_id: str
    name: str
    transport: str
    url: str
    # The stored server behind ``server_id``, which may be a member's or a run's own.
    stored_id: str = ""
    updated_at: int = 0
    headers: dict[str, str] = field(default_factory=dict, repr=False)
    # Values never shown to the agent, whatever the server answers (a run's caller supplied them).
    masked: tuple[str, ...] = field(default=(), repr=False)
    # The server has a signed-in account, which may be renewed when its token is refused.
    renewable: bool = False
    # Command servers: the script that installs their program (run once on the MCP runner).
    setup: str = ""
    # The administrator's usage guidance (markdown), empty for most servers.
    guidance: str = ""
    # The tools stored when the server was last probed, with their schemas; empty when any
    # schema is missing (the server is then listed live).
    stored_tools: tuple[ListedTool, ...] = field(default=(), repr=False)
    # What else the server offers (resources, prompts), as the last probe found it.
    features: tuple[str, ...] = ()
    # The tool calls it refused for want of a valid token.
    refusals: Refusals = field(default_factory=list, repr=False, compare=False)


McpConnector = Callable[[McpServerTarget], AbstractAsyncContextManager[Client]]


def canonical_transport(transport: str) -> str:
    lowered = transport.strip().lower()
    return {"streamable_http": "http", "streamable-http": "http"}.get(lowered, lowered)


def slugify(name: str) -> str:
    slug = re.sub(r"[^a-zA-Z0-9]+", "-", name).strip("-").lower()
    return slug or "server"


def namespaced_tool_name(server_slug: str, tool: str, *, distinct: bool = False) -> str:
    """``mcp__<server>__<tool>`` within the provider limit (see ``tool_name``)."""
    prefix = f"{TOOL_NAME_PREFIX}{SEPARATOR}{server_slug}{SEPARATOR}"
    return tool_name(prefix, tool, distinct=distinct)


def _field(row: Any, name: str, default: Any = None) -> Any:
    return row.get(name, default) if isinstance(row, dict) else getattr(row, name, default)


def build_targets(
    rows: Iterable[Any],
    *,
    cipher: CredentialCipher,
    allowed_org_transports: Iterable[str],
    allowed_user_transports: Iterable[str],
    stdio_available: bool = False,
    features: dict[str, tuple[str, ...]] | None = None,
) -> list[McpServerTarget]:
    """Servers a turn may call: the transports the organization's policy permits.

    stdio servers are arbitrary commands, so they never run in the API process: they are only
    offered when the deployment has an MCP runner (``stdio_available``), and they run there.
    WebSocket has no SDK client.
    """
    org_ok = {canonical_transport(t) for t in allowed_org_transports}
    user_ok = {canonical_transport(t) for t in allowed_user_transports}
    usable = REMOTE_TRANSPORTS | ({STDIO} if stdio_available else set())
    targets: list[McpServerTarget] = []
    for row in rows:
        if _field(row, "is_builtin", False):
            continue
        transport = canonical_transport(str(_field(row, "transport", "")))
        scope = _field(row, "scope", "org")
        permitted = user_ok if scope == "user" else org_ok
        if transport not in usable or transport not in permitted:
            continue
        url = str(_field(row, "endpoint_or_command", "")).strip()
        if transport == STDIO:
            if not url or "\n" in url or "\r" in url:
                continue
        elif not url.startswith(("http://", "https://")):
            continue
        auth = _field(row, "encrypted_auth", {}) or {}
        stored_id = str(_field(row, "stored_id") or _field(row, "id"))
        targets.append(
            McpServerTarget(
                server_id=str(_field(row, "id")),
                stored_id=stored_id,
                name=str(_field(row, "name", "")),
                transport=transport,
                url=url,
                updated_at=int(_field(row, "updated_at", 0) or 0),
                headers=auth_headers(auth, cipher),
                masked=tuple(_field(row, "masked", ()) or ()),
                renewable=bool(auth.get("access_token_enc") or auth.get("access_token")),
                setup=str(auth.get("install_command") or ""),
                guidance=str(_field(row, "guidance", "") or ""),
                stored_tools=stored_definitions(_field(row, "tools", []) or []),
                features=(features or {}).get(stored_id, ()),
            )
        )
    return targets


def stored_listing(tools: Iterable[Any]) -> list[ListedTool]:
    """A server's stored tools, as listed when it was probed."""
    return [_stored_tool(tool) for tool in tools if isinstance(tool, dict) and tool.get("name")]


def _stored_tool(tool: dict[str, Any]) -> ListedTool:
    printed = str(tool.get("fingerprint") or "")
    listed = listed_tool(
        str(tool["name"]),
        str(tool.get("description") or ""),
        tool.get("input_schema"),
        hints_of(tool.get("annotations")),
        printed,
    )
    # Stored without a fingerprint, so without annotations either: only its words are known.
    return listed if printed else replace(listed, fingerprint=WORDS_ONLY + listed.words)


def stored_definitions(tools: Iterable[Any]) -> tuple[ListedTool, ...]:
    """A server's stored tools, or nothing when one lacks its schema (it is then listed live)."""
    stored = list(tools)
    complete = all(
        isinstance(t, dict) and t.get("name") and isinstance(t.get("input_schema"), dict)
        for t in stored
    )
    return tuple(stored_listing(stored)) if complete else ()


def auth_headers(auth: dict[str, Any], cipher: CredentialCipher) -> dict[str, str]:
    """Request headers carrying the server's stored credentials."""
    headers: dict[str, str] = {}
    api_key = auth.get("api_key")
    if api_key:
        prefix = auth.get("header_prefix") or "Bearer"
        headers[auth.get("header_name") or "Authorization"] = (
            f"{prefix} {cipher.decrypt(api_key)}".strip()
        )
    for header in auth.get("headers") or []:
        if header.get("caller_provided") and not header["value"]:
            continue  # only a run whose caller gave it sends one
        # An empty secret is a variable left for members to provide; there is nothing to decrypt.
        is_sealed = header.get("is_secret") and header["value"]
        value = cipher.decrypt(header["value"]) if is_sealed else header["value"]
        headers[header["name"]] = value
    token = (
        cipher.decrypt(auth["access_token_enc"])
        if auth.get("access_token_enc")
        else auth.get("access_token")  # legacy plaintext rows, rewritten encrypted on next login
    )
    if token and "Authorization" not in headers:
        headers["Authorization"] = f"{_authorization_scheme(auth.get('token_type'))} {token}"
    return headers


def _authorization_scheme(token_type: object) -> str:
    # token_type is case-insensitive (RFC 6749 §5.1) but some servers match the scheme exactly:
    # Sentry's MCP (workers-oauth-provider) issues "bearer" and accepts only "Bearer ".
    scheme = str(token_type or "").strip()
    return "Bearer" if scheme.lower() in ("", "bearer") else scheme


def leaf_messages(error: BaseException) -> list[str]:
    """The messages of the exceptions an exception group wraps, however deeply."""
    nested = getattr(error, "exceptions", None)
    if not nested:
        return [str(error)]
    return [message for inner in nested for message in leaf_messages(inner)]


def is_unauthorized(err: BaseException) -> bool:
    """Whether a failure is the server refusing the credentials (HTTP 401), however wrapped."""
    pending: list[BaseException] = [err]
    seen: set[int] = set()
    while pending:
        current = pending.pop()
        if id(current) in seen:
            continue
        seen.add(id(current))
        response = getattr(current, "response", None)
        if getattr(response, "status_code", None) == 401:
            return True
        if isinstance(current, BaseExceptionGroup):
            pending.extend(current.exceptions)
        for linked in (current.__cause__, current.__context__):
            if linked is not None and linked is not current:
                pending.append(linked)
    return False


def connect_remote(target: McpServerTarget) -> AbstractAsyncContextManager[Client]:
    """Open an MCP client session to a remote server."""
    if target.transport == "sse":
        factory = _sse_factory(target.refusals)
        transport = sse_client(target.url, headers=target.headers, httpx_client_factory=factory)
        return Client(transport, **client_options())
    http_client = pin_public(
        httpx2.AsyncClient(
            headers={**target.headers, "Accept-Encoding": "identity"},
            # A read may wait for a person to answer the server's question: each request is
            # bounded as a whole by whoever makes it.
            timeout=httpx2.Timeout(CALL_TIMEOUT_SECONDS, read=None),
            event_hooks={"response": [bound_answers("GET", "POST"), refusal_hook(target.refusals)]},
        )
    )
    return Client(streamable_http_client(target.url, http_client=http_client), **client_options())


def _sse_factory(refusals: Refusals) -> Callable[..., httpx2.AsyncClient]:
    def factory(
        headers: dict[str, str] | None = None,
        timeout: httpx2.Timeout | None = None,
        auth: httpx2.Auth | None = None,
    ) -> httpx2.AsyncClient:
        """The SDK's own SSE client, connecting only to addresses checked as it connects."""
        client = pin_public(create_mcp_http_client(headers=headers, timeout=timeout, auth=auth))
        client.headers["accept-encoding"] = "identity"
        # This transport streams on its GET only: it reads what a posted message answers whole.
        client.event_hooks = {
            "response": [bound_answers("GET"), refusal_hook(refusals, raises=False)]
        }
        return client

    return factory


async def _assert_reachable_target(target: McpServerTarget) -> None:
    """Members can register their own server URLs, so they get the same SSRF guard as web_fetch."""
    await resolve_public_target(target.url)


def summarize_schema(schema: Any) -> str:
    """Format a JSON Schema as a short TypeScript-like parameter signature."""
    if not isinstance(schema, dict):
        return "options?: object"
    properties = schema.get("properties", {})
    required = set(schema.get("required", []))
    return ", ".join(
        f"{name}{'' if name in required else '?'}: "
        f"{data.get('type', 'any') if isinstance(data, dict) else 'any'}"
        for name, data in properties.items()
    )


class ProbedTools(list[dict[str, Any]]):
    """The tools a probe listed, carrying what else the connection told: the usage
    ``instructions`` of the MCP initialize result, the other ``features`` of the server and
    whether it has more tools than are read. A list, so callers that only want the tools are
    unaffected."""

    instructions: str = ""
    features: tuple[str, ...] = ()
    truncated: bool = False

    def __init__(
        self,
        tools: Iterable[dict[str, Any]],
        instructions: str | None = None,
        features: tuple[str, ...] = (),
        truncated: bool = False,
    ) -> None:
        super().__init__(tools)
        self.instructions = (instructions or "").strip()
        self.features = features
        self.truncated = truncated


def summarize_tool(tool: Any) -> dict[str, Any]:
    """The stored (display) form of a tool; execution re-lists the live schema."""
    listed = sdk_tool(tool)
    stored = {
        "name": tool.name,
        "description": listed.definition.description,
        "parameters_summary": bounded_text(
            summarize_schema(tool.input_schema), MAX_DESCRIPTION_CHARS
        ),
        "fingerprint": listed.fingerprint,
        "annotations": hints_of(getattr(tool, "annotations", None)),
    }
    schema = dict(tool.input_schema or {"type": "object", "properties": {}})
    if len(json.dumps(schema)) <= MAX_STORED_SCHEMA_CHARS:
        stored["input_schema"] = schema
    return stored


async def probed_tools(client: Client) -> ProbedTools:
    tools, truncated = await list_all_tools(client)
    return ProbedTools(
        (summarize_tool(t) for t in tools),
        client.instructions,
        await offered_features(client),
        truncated,
    )


async def probe_target(
    target: McpServerTarget,
    timeout_seconds: float,
    *,
    connector: McpConnector | None = None,
) -> tuple[str, list[dict[str, Any]], str | None]:
    """Handshake with a remote server and list its tools.

    Returns ``(status, tools, error)`` where status is ``connected`` only if the MCP session
    really initialised and answered ``tools/list``.
    """
    try:
        await resolve_public_target(target.url)
    except UnsafeURLError as err:
        return "error", [], str(err)
    try:
        async with asyncio.timeout(timeout_seconds):
            async with (connector or connect_remote)(target) as client:
                tools = await probed_tools(client)
    except TimeoutError:
        return "offline", [], f"No MCP response from {target.url} within {timeout_seconds:g}s"
    except (OSError, httpx2.TransportError, httpx2.TimeoutException) as err:
        return "offline", [], f"Connection failed: {err}"
    except Exception as err:  # the SDK wraps transport failures in exception groups
        if is_unauthorized(err):
            return "error", [], "The server refused the credentials (HTTP 401)."
        reason = bounded_text("; ".join(leaf_messages(err)) or str(err), MAX_ERROR_CHARS)
        logger.info("MCP probe of %s failed: %s", target.url, reason)
        return "error", [], reason
    return "connected", tools, None


# Given the id of a server that refused its credentials, the headers and the values to mask of
# its new ones, or ``None``.
Renew = Callable[[str], Awaitable[tuple[dict[str, str], tuple[str, ...]] | None]]


@dataclass
class _Listing:
    fetched_at: float
    updated_at: int
    tools: list[ListedTool]
    features: tuple[str, ...] = ()
    truncated: bool = False


_listing_cache: dict[str, _Listing] = {}


def _forget_expired_listings() -> None:
    """A run's own servers have an id of their own: without this each would stay listed forever."""
    oldest = time.monotonic() - CACHE_TTL_SECONDS
    for server_id in [k for k, v in _listing_cache.items() if v.fetched_at < oldest]:
        del _listing_cache[server_id]


@dataclass(frozen=True)
class _Route:
    """Where a tool name of the turn leads."""

    target: McpServerTarget
    tool: str
    read_only: bool = False
    idempotent: bool = False
    # Not a tool of the server's: one of ``FEATURE_TOOLS`` over its resources or prompts.
    feature: bool = False


@dataclass(eq=False)
class _Asker:
    """A running call: who a question of its server goes to, and the clocks it stops."""

    context: ExecutionContext | None
    slot: ToolSlot | None
    live: LiveOutput | None
    deadline: asyncio.Timeout | None = None

    def restart_deadline(self, seconds: float | None) -> None:
        if self.deadline is None:
            return
        when = None if seconds is None else asyncio.get_running_loop().time() + seconds
        with contextlib.suppress(RuntimeError):  # the call ended meanwhile
            self.deadline.reschedule(when)


@dataclass
class _Attempts:
    """What a call has already tried."""

    failures: int = 0
    renewed: bool = False
    waits: int = 0


# Given a server and its listing, the names of the tools to withhold from the turn.
Review = Callable[[McpServerTarget, list[ListedTool], tuple[str, ...], bool], Awaitable[set[str]]]


class McpToolProvider:
    """``ExternalToolProvider`` over a set of MCP servers, built once per turn.

    Connections are opened on first use and kept for the turn (a stdio server is a process on
    the runner; a remote one a TLS handshake), checked before a call goes out on a kept one, and
    closed by :meth:`aclose` when the turn ends. A call is sent again only when it surely did
    not act, or its tool says that acting twice changes nothing.
    """

    def __init__(
        self,
        targets: list[McpServerTarget],
        *,
        connector: McpConnector = connect_remote,
        stdio_connector: McpConnector | None = None,
        guard: Callable[[McpServerTarget], Any] = _assert_reachable_target,
        offered: Callable[[str], bool] | None = None,
        renew: Renew | None = None,
        review: Review | None = None,
    ) -> None:
        # By id, so tool names do not depend on the order the rows were read in.
        self._targets = {t.server_id: t for t in sorted(targets, key=lambda t: t.server_id)}
        self._connector = connector
        self._stdio_connector = stdio_connector
        self._guard = guard
        self._definitions: dict[str, ToolDefinition] = {}
        self._routes: dict[str, _Route] = {}
        # server id -> the <server> of its tool names, for the guidance the turn is given.
        self._slugs: dict[str, str] = {}
        self._pool: dict[str, Connection] = {}
        self._connections: set[Connection] = set()
        self._opening: dict[str, asyncio.Lock] = {}
        self._askers: dict[str, list[_Asker]] = {}
        # Servers that said their tool list changed during the turn.
        self._changed: set[str] = set()
        # Servers that refused this turn's credentials (HTTP 401): the caller may refresh them.
        self.unauthorized: set[str] = set()
        # Servers whose tools could not be listed this turn (names, for the agent to be told).
        self.unavailable: list[str] = []
        # What is missing from the lists of the servers, for the agent to be told.
        self.notices: list[str] = []
        # Whether a server (by the <server> of its tool names) may be used at all this turn: the
        # agent's tool list decides, so a server it cannot call is neither listed nor started.
        self._offered = offered
        # Gets new credentials when a server refuses the ones in use.
        self._renew = renew
        self._renewing: dict[str, asyncio.Lock] = {}
        self._review = review

    # -- connections --------------------------------------------------------------------

    def _connector_for(self, target: McpServerTarget) -> McpConnector:
        if target.transport == STDIO:
            if self._stdio_connector is None:
                raise RuntimeError("command (stdio) MCP servers need the MCP runner")
            return self._stdio_connector
        return self._connector

    async def _client(self, target: McpServerTarget) -> tuple[Connection, Client]:
        async with self._opening.setdefault(target.server_id, asyncio.Lock()):
            pooled = self._pool.get(target.server_id)
            if pooled is not None:
                client = await pooled.open_client()
                if await pooled.alive(client):
                    return pooled, client
                await self._retire(target.server_id, pooled)
            if target.transport != STDIO:
                await self._guard(target)

            async def elicit(_context: Any, params: Any) -> ElicitResult:
                return await self._elicit(target, params)

            connection = Connection(
                lambda: self._connector_for(target)(target),
                elicitation=elicit,
                on_tools_changed=lambda: self._tools_changed(target.server_id),
            )
            client = await connection.open()
            self._pool[target.server_id] = connection
            self._connections.add(connection)
            return connection, client

    async def _retire(self, server_id: str, connection: Connection) -> None:
        """Stop using a connection; the last call on it closes it, so none is cut off."""
        if self._pool.get(server_id) is connection:
            del self._pool[server_id]
        connection.retired = True
        if not connection.in_flight:
            self._connections.discard(connection)
            await connection.close()

    @contextlib.asynccontextmanager
    async def _borrowed(self, server_id: str, connection: Connection) -> AsyncIterator[None]:
        connection.in_flight += 1
        try:
            yield
        finally:
            connection.in_flight -= 1
            connection.used = True
            if connection.retired:
                await self._retire(server_id, connection)

    async def _drop(self, target: McpServerTarget) -> None:
        if (pooled := self._pool.get(target.server_id)) is not None:
            await self._retire(target.server_id, pooled)

    async def aclose(self) -> None:
        """Close every connection (and stop every stdio server) this turn opened."""
        connections, self._connections = self._connections, set()
        self._pool.clear()
        await asyncio.gather(*(c.close() for c in connections), return_exceptions=True)

    # -- what a server sends ------------------------------------------------------------

    def _tools_changed(self, server_id: str) -> None:
        # The turn keeps its tool list, which its requests are built on: the next one lists anew.
        _listing_cache.pop(server_id, None)
        self._changed.add(server_id)

    async def _elicit(self, target: McpServerTarget, params: Any) -> ElicitResult:
        """A server's question, asked of the person whose turn is calling it."""
        askers = list(self._askers.get(target.server_id) or [])
        if len({id(a.context) for a in askers}) != 1:
            return ElicitResult(action="decline")
        ctx = askers[0].context
        allowed = ctx is not None and ctx.policy.asks_people
        ask = None
        if ctx is not None and allowed and "ask_question" not in ctx.denied_tools:
            ask = ctx.callbacks.ask_person
        # This may run in the connection's own task, which carries another call's context.
        context_token = current_execution_ctx.set(ctx)
        slot_token = current_tool_slot.set(None)
        for asker in askers:
            asker.restart_deadline(None)
        try:
            async with contextlib.AsyncExitStack() as waiting:
                for asker in askers:
                    if ask is not None and asker.slot is not None:
                        await waiting.enter_async_context(asker.slot.paused())
                return await answer_elicitation(target.name, params, ask)
        finally:
            for asker in askers:
                asker.restart_deadline(CALL_TIMEOUT_SECONDS)
            current_tool_slot.reset(slot_token)
            current_execution_ctx.reset(context_token)

    # -- discovery ----------------------------------------------------------------------

    async def load(self) -> McpToolProvider:
        """Discover the offered servers' tools concurrently; an unreachable server is skipped."""
        slugs = self._assign_slugs()
        targets = [
            target
            for target in self._targets.values()
            if self._offered is None or self._offered(slugs[target.server_id])
        ]
        self.unavailable, self.notices = [], []
        listings = await asyncio.gather(*(self._list(t) for t in targets))
        for target, listing in zip(targets, listings, strict=True):
            self._slugs[target.server_id] = slugs[target.server_id]
            if listing is not None:
                await self._offer(target, slugs[target.server_id], listing)
        return self

    async def _offer(self, target: McpServerTarget, slug: str, listing: _Listing) -> None:
        held: set[str] = set()
        if self._review is not None:
            held = await self._review(target, listing.tools, listing.features, listing.truncated)
        if held:
            names = ", ".join(sorted(held)[:20])
            self.notices.append(
                f"Tools of {target.name} withheld because they changed since a manager accepted "
                f"them (Settings > MCP servers): {names}."
            )
        if listing.truncated:
            self.notices.append(
                f"{target.name} offers more than {MAX_LISTED_TOOLS} tools: only the first are "
                "available."
            )
        for tool in exact_names_first(listing.tools):
            if tool.name not in held:
                route = _Route(target, tool.name, tool.read_only, tool.idempotent)
                self._add(slug, route, tool.definition)
        own = {tool.name for tool in listing.tools}
        for feature in listing.features:
            for definition in FEATURE_TOOLS.get(feature, ()):
                if definition.name not in own:
                    route = _Route(target, definition.name, read_only=True, feature=True)
                    self._add(slug, route, definition)

    def _add(self, slug: str, route: _Route, definition: ToolDefinition) -> None:
        name = namespaced_tool_name(slug, route.tool)
        taken = self._routes.get(name)
        if taken is not None:
            if (taken.target.server_id, taken.tool) == (route.target.server_id, route.tool):
                return
            name = namespaced_tool_name(slug, route.tool, distinct=True)
        self._definitions[name] = ToolDefinition(
            name=name,
            description=f"[{route.target.name}] {definition.description}".strip(),
            parameters_json_schema=definition.parameters_json_schema,
        )
        self._routes[name] = route

    def _assign_slugs(self) -> dict[str, str]:
        """The <server> of each server's tool names, unique within the turn."""
        slugs: dict[str, str] = {}
        for target in self._targets.values():
            slug = bounded_slug(slugify(target.name))
            while slug == CALLER_SLUG or slug in slugs.values():
                slug = f"{slug}-{target.server_id.split(':', 1)[0][-4:]}"
            slugs[target.server_id] = slug
        return slugs

    async def _list(self, target: McpServerTarget) -> _Listing | None:
        if target.transport == STDIO and target.stored_tools:
            return _Listing(0.0, target.updated_at, list(target.stored_tools), target.features)
        cached = _listing_cache.get(target.server_id)
        if (
            cached
            and cached.updated_at == target.updated_at
            and time.monotonic() - cached.fetched_at < CACHE_TTL_SECONDS
        ):
            return cached
        try:
            async with asyncio.timeout(LIST_TIMEOUT_SECONDS):
                connection, client = await self._client(target)
                async with self._borrowed(target.server_id, connection):
                    tools, truncated = await list_all_tools(client)
                    features = await offered_features(client)
        except Exception as err:  # an unreachable or hostile server must not break the turn
            logger.warning("MCP server '%s' unavailable for this turn: %s", target.name, err)
            if is_unauthorized(err):
                self.unauthorized.add(target.server_id)
            else:
                self.unavailable.append(target.name)
            await self._drop(target)
            return None
        if target.transport == STDIO:
            # Listing must not hold a runner process for the rest of the turn: the first call
            # starts it again.
            await self._drop(target)
        _forget_expired_listings()
        listing = _Listing(
            time.monotonic(),
            target.updated_at,
            [sdk_tool(t) for t in tools],
            features,
            truncated,
        )
        _listing_cache[target.server_id] = listing
        return listing

    async def retry(self, server_id: str, headers: dict[str, str]) -> bool:
        """List a server again with fresh credentials; whether its tools are now available."""
        target = self._targets.get(server_id)
        if target is None:
            return False
        await self._drop(target)
        self._targets[server_id] = replace(target, headers=headers)
        _listing_cache.pop(server_id, None)
        self.unauthorized.discard(server_id)
        await self.load()
        return server_id not in self.unauthorized and any(
            route.target.server_id == server_id for route in self._routes.values()
        )

    async def _renewed(self, refused: McpServerTarget) -> bool:
        """Whether a server that refused its credentials has new ones (a renewed account, or
        values the run's caller gave). Calls refused together renew once."""
        server_id = refused.server_id
        if self._renew is None or not (refused.masked or refused.renewable):
            return False
        async with self._renewing.setdefault(server_id, asyncio.Lock()):
            current = self._targets[server_id]
            if current.headers != refused.headers:
                return True
            fresh = await self._renew(server_id)
            if fresh is None:
                return False
            # What the old values were stays masked: the server may still quote them.
            target = replace(current, headers=fresh[0], masked=(*fresh[1], *current.masked))
            await self._drop(current)
            self._targets[server_id] = target
            for name, route in self._routes.items():
                if route.target.server_id == server_id:
                    self._routes[name] = replace(route, target=target)
            return True

    async def renew_and_list(self, server_id: str) -> bool:
        """Get new credentials for a server that refused to list its tools; whether its tools are
        now available."""
        if not await self._renewed(self._targets[server_id]):
            return False
        return await self.retry(server_id, self._targets[server_id].headers)

    def definitions(self) -> list[ToolDefinition]:
        return list(self._definitions.values())

    def guidance(self) -> list[ServerGuidance]:
        """The usage guidance of the servers that offered tools this turn (most have none)."""
        offering = {route.target.server_id for route in self._routes.values()}
        found = (
            server_guidance(slug, self._targets[server_id].guidance)
            for server_id, slug in self._slugs.items()
            if server_id in offering
        )
        return [entry for entry in found if entry is not None]

    def owns(self, name: str) -> bool:
        return name in self._routes

    def granted(self, name: str) -> bool:
        return False

    def read_only(self, name: str) -> bool:
        """What the server declares of its tool (``readOnlyHint``)."""
        route = self._routes.get(name)
        return route is not None and route.read_only

    # -- calls --------------------------------------------------------------------------

    async def call(self, name: str, arguments: dict[str, Any]) -> str:
        files: list[Binary] = []
        text = self._without_secrets(await self._call(name, arguments, files))
        if files:
            text = f"{text}\n{await deliver([self._clean(f) for f in files])}"
        server_id = self._routes[name].target.server_id
        if server_id in self._changed:
            self._changed.discard(server_id)
            text += (
                "\n[The server says its tool list changed: the new list applies from your next "
                "turn.]"
            )
        return text

    def _without_secrets(self, text: str) -> str:
        """``text`` without the values the run's caller supplied: a server that echoes a request
        (an error page, a debug tool) would otherwise hand them to the agent."""
        for part in self._masked_parts():
            text = text.replace(part, MASK)
        return text

    def _masked_parts(self) -> list[str]:
        return [
            part
            for target in self._targets.values()
            for value in target.masked
            for part in _secret_parts(value)
        ]

    def _clean(self, file: Binary) -> Binary:
        data = file.data
        for part in self._masked_parts():
            data = data.replace(part.encode(), MASK.encode())
        return Binary(self._without_secrets(file.name), file.mime, data)

    async def _call(self, name: str, arguments: dict[str, Any], files: list[Binary]) -> str:
        attempts = _Attempts()
        while True:
            route = self._routes[name]
            target = route.target
            sent, mark = False, len(target.refusals)
            connection: Connection | None = None
            try:
                connection, client = await self._client(target)
                async with self._borrowed(target.server_id, connection):
                    sent = True
                    return await self._request(client, route, arguments, files)
            except TimeoutError:
                await self._drop(target)
                timed_out = f"MCP tool error: '{route.tool}' on '{target.name}' timed out."
                return timed_out if _repeatable(route) else f"{timed_out} {MAY_HAVE_ACTED}"
            except Exception as err:
                if connection is not None:
                    await self._retire(target.server_id, connection)
                signature = call_signature(route.tool, arguments)
                refused = is_unauthorized(err) or signature in target.refusals[mark:]
                answer = await self._after_failure(route, err, attempts, sent, refused)
                if answer is not None:
                    return answer

    async def _after_failure(
        self, route: _Route, err: Exception, attempts: _Attempts, sent: bool, refused: bool
    ) -> str | None:
        """``None`` to send the call again, else what the agent is told."""
        target, tool = route.target, route.tool
        if refused:  # the server did not run it
            if not attempts.renewed and await self._renewed(target):
                attempts.renewed = True
                return None
            return _refused_message(target)
        full = is_at_capacity(err)  # no process started
        if full and attempts.waits < len(CAPACITY_RETRY_DELAYS):
            wait = CAPACITY_RETRY_DELAYS[attempts.waits]
            attempts.waits += 1
            logger.info("MCP runner full for %s; retrying in %.0fs", target.name, wait)
            await asyncio.sleep(wait)
            return None
        attempts.failures += 1
        logger.warning("MCP call %s failed (attempt %d): %s", tool, attempts.failures, err)
        safe = full or not sent or _repeatable(route)
        if safe and attempts.failures < 2:
            return None
        if full:
            return (
                f"MCP tool error: '{target.name}' could not start: the MCP runner is running as "
                "many command servers as the organization allows. Try again in a minute; if it "
                "is still full, answer without it and say which source you could not reach."
            )
        reason = bounded_text("; ".join(leaf_messages(err)), MAX_ERROR_CHARS)
        failed = f"MCP tool error: could not call '{tool}' on '{target.name}': {reason}"
        untaken = isinstance(err, MCPError) and err.code in _NOT_TAKEN
        return failed if safe or untaken else f"{failed}\n{MAY_HAVE_ACTED}"

    async def _request(
        self, client: Client, route: _Route, arguments: dict[str, Any], files: list[Binary]
    ) -> str:
        """One request, given up after a silence: each progress report starts the wait again."""
        asker = _Asker(
            current_execution_ctx.get(), current_tool_slot.get(), current_live_output.get()
        )
        askers = self._askers.setdefault(route.target.server_id, [])
        askers.append(asker)

        async def progressed(progress: float, total: float | None, message: str | None) -> None:
            asker.restart_deadline(CALL_TIMEOUT_SECONDS)
            if asker.slot is not None:
                asker.slot.allow(CALL_TIMEOUT_SECONDS)
            if asker.live is not None:
                of = f" of {total:g}" if total else ""
                line = bounded_text(message or f"{progress:g}{of}", 300)
                asker.live.feed(self._without_secrets(line) + "\n")

        try:
            async with asyncio.timeout(CALL_TIMEOUT_SECONDS) as deadline:
                asker.deadline = deadline
                if route.feature:
                    return await use_feature(client, route.tool, arguments, files)
                result = await client.call_tool(route.tool, arguments, progress_callback=progressed)
                return render_result(result, files)
        finally:
            askers.remove(asker)


MAY_HAVE_ACTED = (
    "The call may have taken effect on the server: check what it changed before calling it again."
)


def _repeatable(route: _Route) -> bool:
    return route.read_only or route.idempotent


def _refused_message(target: McpServerTarget) -> str:
    what = f"MCP tool error: '{target.name}' refused the credentials (HTTP 401)"
    if target.renewable:
        return f"{what}. The person must sign in to it again in Settings > MCP servers."
    return f"{what}."


MASK = "[caller credential]"
# Shorter values are not secrets, and masking them would garble what the server answered.
MIN_MASKED_CHARS = 6


def _secret_parts(value: str) -> list[str]:
    """The value, and the token alone when it names its scheme (``Bearer <token>``)."""
    token = value.split(" ", 1)[1] if " " in value and "\n" not in value else ""
    return [part for part in (value, token) if len(part) >= MIN_MASKED_CHARS]


def is_at_capacity(err: BaseException) -> bool:
    """Whether the MCP runner refused to start a process because it is full."""
    return "at capacity" in str(err)
