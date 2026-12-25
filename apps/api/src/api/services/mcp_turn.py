"""MCP server rows -> the tools a turn may use (shared by the MCP routers and the turn engine)."""

import logging
import time
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from config_engine.crypto import CredentialCipher
from fastapi import (
    Request,
)
from sqlalchemy import select

from api.db.models import (
    McpServerEntityModel,
)
from api.services.mcp_engine import (
    OAUTH_TOKEN_KEYS,
    oauth_token_needs_refresh,
    refresh_oauth_tokens,
)
from api.services.mcp_member_env import apply_member_values, member_values, overridable_names
from api.services.mcp_member_tokens import McpMemberTokenStore, is_member_mode
from api.services.mcp_runner import connect_stdio, runner_config
from api.services.mcp_runtime import McpToolProvider, Renew, auth_headers, namespaced_tool_name
from api.services.mcp_runtime import build_targets as build_mcp_targets
from api.services.mission_records import RUN_ID_KEY
from api.services.ownership import owner_of, visible, visible_clause
from api.services.run_credentials import (
    RunCredentialStore,
    Sealed,
    apply_caller_values,
    caller_value_names,
    plain_values,
)
from api.services.settings import (
    effective_settings,
)
from api.services.teams import turn_viewer
from specifications.interfaces.ownership import Owner, is_shared
from specifications.interfaces.session import SessionRecord, restriction_of

logger = logging.getLogger(__name__)


# --- MCP SERVER REGISTRY & ENCRYPTED AUTH STORAGE ---

_cipher = CredentialCipher()


# Development-only registry used when no database is configured, keyed by server id; every
# record carries its organization. There are no pre-seeded "built-in" servers: the sandbox file
# and git tools are the agent's own tools, not MCP servers, and a server that does not exist
# must never be listed as connected.
_mcp_servers_store: dict[str, dict[str, Any]] = {}


def _probe_timestamp() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


async def _rows_with_member_tokens(
    db_mgr: Any, org_id: str, user_id: str, rows: list[Any], needs_sign_in: list[str] | None = None
) -> list[Any]:
    """Give each per-member server the *caller's* tokens, and drop it for a caller with none.

    Such a server is shared configuration but personal credentials: the turn of a member who has
    not connected an account must not run with someone else's, and one member's listing must not
    be served to another (the id is made member-specific for that reason).
    """
    shared_mode = [r for r in rows if is_member_mode(_row_auth(r))]
    if not shared_mode:
        return rows
    store = McpMemberTokenStore(db_mgr)
    resolved: list[Any] = []
    for row in rows:
        auth = _row_auth(row)
        if not is_member_mode(auth):
            resolved.append(row)
            continue
        row_id = str(_row_value(row, "id"))
        tokens = await store.get(org_id, row_id, user_id)
        if tokens and oauth_token_needs_refresh({**auth, **tokens}):
            merged = {**auth, **tokens}
            if await refresh_oauth_tokens(merged):
                tokens = {k: merged[k] for k in OAUTH_TOKEN_KEYS if k in merged}
                await store.put(org_id, row_id, user_id, tokens)
        if not tokens or not _signed_in(tokens):
            if needs_sign_in is not None:
                needs_sign_in.append(str(_row_value(row, "name")))
            continue
        resolved.append(
            {
                "id": f"{row_id}:{user_id}",
                "name": _row_value(row, "name"),
                "transport": _row_value(row, "transport"),
                "scope": _row_value(row, "scope") or "org",
                "endpoint_or_command": _row_value(row, "endpoint_or_command"),
                "guidance": _row_value(row, "guidance") or "",
                "is_builtin": False,
                "updated_at": _row_value(row, "updated_at") or 0,
                "encrypted_auth": {
                    **{k: v for k, v in auth.items() if k not in OAUTH_TOKEN_KEYS},
                    **tokens,
                },
            }
        )
    return resolved


async def _rows_with_member_env(
    db_mgr: Any, org_id: str, user_id: str, rows: list[Any]
) -> list[Any]:
    """Run each command server with the caller's own values for the variables they may override.

    A server the caller must supply a value for, and has not, is dropped for them. The id is made
    member-specific whenever a value changes so that nothing cached for one member is served to
    another.
    """
    store = McpMemberTokenStore(db_mgr)
    resolved: list[Any] = []
    for row in rows:
        auth = _row_auth(row)
        if not overridable_names(auth) or not is_shared(str(_row_value(row, "scope") or "org")):
            resolved.append(row)
            continue
        row_id = str(_row_value(row, "id"))
        own = await member_values(store, org_id, row_id, user_id)
        merged = apply_member_values(auth, own)
        if merged is None:
            continue
        resolved.append(
            {
                "id": f"{row_id}:{user_id}" if own else row_id,
                "name": _row_value(row, "name"),
                "transport": _row_value(row, "transport"),
                "scope": _row_value(row, "scope") or "org",
                "endpoint_or_command": _row_value(row, "endpoint_or_command"),
                "guidance": _row_value(row, "guidance") or "",
                "is_builtin": False,
                "updated_at": _row_value(row, "updated_at") or 0,
                "encrypted_auth": merged,
            }
        )
    return resolved


def _with_caller_values(rows: list[Any], given: Sealed, run_id: str) -> list[Any]:
    """Give each server whose values a run's caller provides this run's, and drop it when they are
    missing. The id is the run's own, so nothing cached for one caller is served to another."""
    resolved: list[Any] = []
    for row in rows:
        auth = _row_auth(row)
        if not caller_value_names(auth):
            resolved.append(row)
            continue
        row_id = str(_row_value(row, "id"))
        mine = given.get(row_id.split(":", 1)[0])
        merged = apply_caller_values(auth, str(_row_value(row, "endpoint_or_command")), mine)
        if merged is None or mine is None:
            continue
        resolved.append(
            {
                "id": f"{row_id}:{run_id}",
                "name": _row_value(row, "name"),
                "transport": _row_value(row, "transport"),
                "scope": _row_value(row, "scope") or "org",
                "endpoint_or_command": _row_value(row, "endpoint_or_command"),
                "guidance": _row_value(row, "guidance") or "",
                "is_builtin": False,
                "updated_at": _row_value(row, "updated_at") or 0,
                "encrypted_auth": merged,
                "masked": plain_values(mine),
            }
        )
    return resolved


# Asks the caller of a live run for a server's new credentials: (server id, its name, the sealed
# values it refused) -> the new ones, or ``None`` when the caller gives none.
AskCaller = Callable[[str, str, dict[str, Any]], Awaitable[dict[str, Any] | None]]


def _renewal(rows: list[Any], given: Sealed, ask: AskCaller) -> Renew:
    """How a turn's provider gets new credentials for a server that refused the caller's."""
    by_id = {str(_row_value(row, "id")): row for row in rows}

    async def renew(server_id: str) -> tuple[dict[str, str], tuple[str, ...]] | None:
        row, base_id = by_id[server_id], server_id.split(":", 1)[0]
        fresh = await ask(base_id, str(_row_value(row, "name")), given[base_id])
        merged = apply_caller_values(
            _row_auth(row), str(_row_value(row, "endpoint_or_command")), fresh
        )
        if merged is None or fresh is None:
            return None
        given[base_id] = fresh
        return auth_headers(merged, _cipher), plain_values(fresh)

    return renew


async def credentials_of_run(db_mgr: Any, session: SessionRecord) -> tuple[Sealed, str]:
    """The values the caller of the session's current run supplied, and the run's id: none unless
    that run goes on."""
    restriction = restriction_of(session.metadata)
    run_id = str(session.metadata.get(RUN_ID_KEY) or "") if restriction is not None else ""
    if restriction is None or not restriction.running or not run_id:
        return {}, ""
    return await RunCredentialStore(db_mgr).get(session.tenant_org_id, run_id), run_id


async def servers_by_id(
    db_mgr: Any, org_id: str, server_ids: Sequence[str]
) -> dict[str, dict[str, Any]]:
    """What a mission needs to know of these servers of the organization, by id."""
    if db_mgr is None:
        rows: list[Any] = [
            s
            for s in _mcp_servers_store.values()
            if s["id"] in server_ids and s.get("org_id") == org_id
        ]
    else:
        async with db_mgr.session(tenant_org_id=org_id) as session:
            found = await session.execute(
                select(McpServerEntityModel).where(
                    McpServerEntityModel.org_id == org_id, McpServerEntityModel.id.in_(server_ids)
                )
            )
            rows = list(found.scalars())
    fields = ("name", "transport", "endpoint_or_command", "scope", "user_id", "team_id")
    return {
        str(_row_value(row, "id")): {
            **{name: _row_value(row, name) for name in fields},
            "encrypted_auth": _row_auth(row),
        }
        for row in rows
    }


def _row_value(row: Any, name: str) -> Any:
    return row.get(name) if isinstance(row, dict) else getattr(row, name, None)


def _row_auth(row: Any) -> dict[str, Any]:
    return dict(_row_value(row, "encrypted_auth") or {})


# The status of an OAuth server whose account is missing or no longer accepted.
NEEDS_SIGN_IN = "needs_sign_in"
# The status of a server that did not answer without the values only a run's caller provides.
AWAITS_CALLER = "awaits_caller"


def _probed_status(
    status: str, error: str | None, auth_type: str | None, auth: dict[str, Any]
) -> str:
    """A refused OAuth server waits for a sign-in, and one whose caller provides its values for a
    run, rather than being reported broken."""
    if status != "connected" and caller_value_names(auth):
        return AWAITS_CALLER
    if status == "connected" or auth_type not in ("oauth", "oauth2"):
        return status
    signed_in = bool(auth.get("access_token_enc")) and auth.get("oauth_mode") != "member"
    if not signed_in or "401" in (error or ""):
        return NEEDS_SIGN_IN
    return status


@dataclass
class McpTurnTools:
    """The MCP tools a turn may use, and the servers the member must sign in to first."""

    provider: McpToolProvider | None
    needs_sign_in: list[str] = field(default_factory=list)
    # Servers the agent may use whose tools could not be listed this turn.
    unavailable: list[str] = field(default_factory=list)
    # Servers that refused the credentials the run's caller supplied.
    refused: list[str] = field(default_factory=list)


def _is_oauth(row: Any) -> bool:
    return str(_row_value(row, "auth_type") or _row_auth(row).get("auth_type") or "") in (
        "oauth",
        "oauth2",
    )


def _signed_in(auth: dict[str, Any]) -> bool:
    """An account whose token is present and not past its expiry."""
    if not (auth.get("access_token_enc") or auth.get("access_token")):
        return False
    expires_at = auth.get("expires_at")
    return not expires_at or time.time() < float(expires_at)


def _usable_rows(rows: list[Any], needs_sign_in: list[str]) -> list[Any]:
    """Rows to connect to: an OAuth server without a working account is reported, not tried."""
    usable: list[Any] = []
    for row in rows:
        auth = _row_auth(row)
        if _is_oauth(row) and not is_member_mode(auth) and not _signed_in(auth):
            needs_sign_in.append(str(_row_value(row, "name")))
            if not isinstance(row, dict):
                row.status = NEEDS_SIGN_IN
            continue
        usable.append(row)
    return usable


async def _load_rows(
    db_mgr: Any, org_id: str, user_id: str, needs_sign_in: list[str], agent_team_id: str | None
) -> list[Any]:
    """The org's servers, the member's teams', the agent's team's and their own, with expiring
    accounts refreshed."""
    viewer = await turn_viewer(db_mgr, org_id, user_id, agent_team_id)
    if db_mgr is None:
        return _usable_rows(
            [
                s
                for s in _mcp_servers_store.values()
                if s.get("org_id") == org_id and visible(s, viewer)
            ],
            needs_sign_in,
        )
    async with db_mgr.session(tenant_org_id=org_id) as session:
        result = await session.execute(
            select(McpServerEntityModel).where(
                McpServerEntityModel.org_id == org_id,
                visible_clause(McpServerEntityModel, viewer),
            )
        )
        rows = list(result.scalars().all())
        for row in rows:
            auth = dict(row.encrypted_auth or {})
            if oauth_token_needs_refresh(auth) and await refresh_oauth_tokens(auth):
                row.encrypted_auth = auth
        usable = _usable_rows(rows, needs_sign_in)
        await session.commit()
    return usable


async def _refreshed_after_rejection(
    db_mgr: Any, org_id: str, user_id: str, server_id: str, rows: list[Any]
) -> dict[str, Any] | None:
    """The server's account refreshed after it refused the token (HTTP 401), else ``None``.

    A token can be refused before its expiry (revoked, rotated); one refresh is worth trying
    before asking the person to sign in again.
    """
    row = next((r for r in rows if str(_row_value(r, "id")) == server_id), None)
    if row is None:
        return None
    auth = _row_auth(row)
    if not await refresh_oauth_tokens(auth):
        return None
    if ":" in server_id and is_member_mode(auth):
        base_id = server_id.split(":", 1)[0]
        tokens = {k: auth[k] for k in OAUTH_TOKEN_KEYS if k in auth}
        await McpMemberTokenStore(db_mgr).put(org_id, base_id, user_id, tokens)
    else:
        await _save_server_auth(db_mgr, org_id, server_id, auth, status="connected")
    return auth


async def _save_server_auth(
    db_mgr: Any, org_id: str, server_id: str, auth: dict[str, Any] | None, status: str
) -> None:
    if db_mgr is None:
        record = _mcp_servers_store.get(server_id)
        if record is not None:
            if auth is not None:
                record["encrypted_auth"] = auth
            record["status"] = status
        return
    async with db_mgr.session(tenant_org_id=org_id) as session:
        entity = (
            await session.execute(
                select(McpServerEntityModel).where(
                    McpServerEntityModel.id == server_id, McpServerEntityModel.org_id == org_id
                )
            )
        ).scalar_one_or_none()
        if entity is not None:
            if auth is not None:
                entity.encrypted_auth = auth
            entity.status = status
            await session.commit()


async def _recover_rejected(
    provider: McpToolProvider,
    db_mgr: Any,
    org_id: str,
    user_id: str,
    rows: list[Any],
    needs_sign_in: list[str],
) -> list[str]:
    """Refresh and retry each server that refused its token; report the ones that stay refused,
    returning those whose credentials the run's caller supplied (nobody can sign in to them)."""
    refused: list[str] = []
    names = {str(_row_value(r, "id")): str(_row_value(r, "name")) for r in rows}
    supplied = {str(_row_value(r, "id")) for r in rows if caller_value_names(_row_auth(r))}
    for server_id in list(provider.unauthorized):
        if server_id in supplied:
            if not await provider.renew_and_list(server_id):
                refused.append(names[server_id])
            continue
        auth = await _refreshed_after_rejection(db_mgr, org_id, user_id, server_id, rows)
        if auth is not None and await provider.retry(server_id, auth_headers(auth, _cipher)):
            continue
        needs_sign_in.append(names.get(server_id, server_id))
        if ":" not in server_id:
            await _save_server_auth(db_mgr, org_id, server_id, None, status=NEEDS_SIGN_IN)
    return refused


def _offered_by(agent_tools: Sequence[str] | None) -> Callable[[str], bool] | None:
    """Whether the agent's tool list names a tool of the server whose tool names start with
    ``mcp__<server>__``; ``None`` (every server) when the agent sets no list."""
    if agent_tools is None or "*" in agent_tools:
        return None
    names = tuple(agent_tools)
    return lambda slug: any(n.startswith(namespaced_tool_name(slug, "")) for n in names)


async def _mcp_tools_for_turn(
    db_mgr: Any,
    org_id: str,
    user_id: str,
    agent_team_id: str | None = None,
    agent_tools: Sequence[str] | None = None,
    given: Sealed | None = None,
    run_id: str = "",
    ask_caller: AskCaller | None = None,
) -> McpTurnTools:
    """The turn's MCP tools: the org's servers, the member's teams' and own, and the servers of
    the team that owns the turn's agent, per the org's policy.

    Command (stdio) servers run on the MCP runner, so they are offered when one is deployed.
    A server the member must sign in to is named instead of silently missing, so the agent can
    say so rather than work without it. ``given`` is what the caller of the mission run
    ``run_id`` supplied: a server that needs such values exists in that run only; ``ask_caller``
    asks for new ones when a server refuses them. With ``agent_tools`` (the agent's tool list), a server
    none of whose tools it may call is neither listed nor started.
    """
    policy = await effective_settings(db_mgr, org_id, "mcp")
    needs_sign_in: list[str] = []
    rows = await _load_rows(db_mgr, org_id, user_id, needs_sign_in, agent_team_id)
    rows = await _rows_with_member_tokens(db_mgr, org_id, user_id, rows, needs_sign_in)
    rows = await _rows_with_member_env(db_mgr, org_id, user_id, rows)
    rows = _with_caller_values(rows, given or {}, run_id)
    runner = runner_config(org_id)
    targets = build_mcp_targets(
        rows,
        cipher=_cipher,
        allowed_org_transports=policy.get("allowed_transports") or [],
        allowed_user_transports=policy.get("user_allowed_transports") or [],
        stdio_available=runner is not None,
    )
    if not targets:
        return McpTurnTools(None, needs_sign_in)

    provider = McpToolProvider(
        targets,
        stdio_connector=connect_stdio(runner, org_id) if runner is not None else None,
        offered=_offered_by(agent_tools),
        renew=_renewal(rows, given or {}, ask_caller) if ask_caller is not None else None,
    )
    await provider.load()
    refused = await _recover_rejected(provider, db_mgr, org_id, user_id, rows, needs_sign_in)
    if provider.definitions():
        return McpTurnTools(provider, needs_sign_in, provider.unavailable, refused)
    await provider.aclose()
    return McpTurnTools(None, needs_sign_in, refused=refused)


def _canonical_transport(transport: str) -> str:
    lowered = transport.strip().lower()
    return {"streamable_http": "http", "websocket": "ws"}.get(lowered, lowered)


def _member_token_store(request: Request) -> McpMemberTokenStore:
    store = getattr(request.app.state, "mcp_member_tokens", None)
    if store is None:
        store = McpMemberTokenStore(getattr(request.app.state, "db_manager", None))
        request.app.state.mcp_member_tokens = store
    return store


async def _with_member_account(
    request: Request, org_id: str, server_id: str, user_id: str, auth: dict[str, Any]
) -> dict[str, Any]:
    """``auth`` with the caller's own tokens on a server where every member signs in.

    The result is for this request only: the member's tokens never go back onto the server.
    """
    if not is_member_mode(auth):
        return auth
    tokens = await _member_token_store(request).get(org_id, server_id, user_id)
    return {**auth, **(tokens or {})}


async def _load_mcp_auth(
    request: Request, org_id: str, server_id: str
) -> tuple[dict[str, Any], Owner]:
    db_mgr = getattr(request.app.state, "db_manager", None)
    if db_mgr:
        async with db_mgr.session(tenant_org_id=org_id) as session:
            entity = (
                await session.execute(
                    select(McpServerEntityModel).where(
                        McpServerEntityModel.id == server_id,
                        McpServerEntityModel.org_id == org_id,
                    )
                )
            ).scalar_one_or_none()
            if entity is None:
                raise LookupError("MCP server not found")
            return dict(entity.encrypted_auth or {}), owner_of(entity)
    record = _mcp_servers_store.get(server_id)
    if record is None or record.get("org_id") != org_id:
        raise LookupError("MCP server not found")
    return dict(record.get("encrypted_auth") or {}), owner_of(record)
