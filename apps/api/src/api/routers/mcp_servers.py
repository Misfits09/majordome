"""MCP server registration, catalog, probing and policy."""

import logging
import time
import uuid
from typing import Any

from config_engine.crypto import CredentialCipher
from fastapi import (
    APIRouter,
    HTTPException,
    Request,
)
from mcp_runner.protocol import is_valid_env_name
from sqlalchemy import delete, select

from api.auth.access import _get_request_identity
from api.auth.capabilities import Capability, has_capability
from api.auth.origin import mcp_oauth_callback_url, public_origin
from api.auth.roles import can_write, require_writer
from api.db.models import (
    McpServerEntityModel,
)
from api.models import (
    AcceptMcpToolChanges,
    CreateMcpServerRequest,
    McpAuthInput,
    McpRunnerStatus,
    McpServerResponseModel,
    McpToolChanges,
    McpToolItem,
    MemberEnvUpdate,
    MemberEnvVariable,
    MemberEnvView,
    ValidateMcpServerRequest,
    ValidateMcpServerResponse,
)
from api.services.audit import AuditService
from api.services.mcp_discovery import DiscoveryError as McpDiscoveryError
from api.services.mcp_discovery import discover as discover_mcp_oauth
from api.services.mcp_engine import (
    OAUTH_TOKEN_KEYS,
    probe_and_fetch_tools,
)
from api.services.mcp_member_env import (
    member_values,
    overridable_names,
    save_member_values,
)
from api.services.mcp_member_tokens import is_member_mode
from api.services.mcp_oauth_setup import MANUAL_CLIENT, needs_settling, settle_oauth
from api.services.mcp_review import accepted, changes_view, reviewed
from api.services.mcp_revocation import revoke
from api.services.mcp_runner import runner_status
from api.services.mcp_runtime import ProbedTools, stored_listing
from api.services.mcp_runtime import auth_headers as mcp_auth_headers
from api.services.mcp_turn import (
    AWAITS_CALLER,
    NEEDS_SIGN_IN,
    _canonical_transport,
    _cipher,
    _mcp_servers_store,
    _member_token_store,
    _probe_timestamp,
    _probed_status,
    _with_member_account,
)
from api.services.ownership import (
    OwnershipError,
    manageable,
    owner_columns,
    owner_for_write,
    owner_of,
    request_viewer,
    visible,
    visible_clause,
)
from api.services.ownership_moves import widens
from api.services.run_credentials import caller_value_names
from api.services.settings import (
    effective_settings,
)
from api.services.teams import note_memory_owned
from specifications.interfaces.ownership import Owner, Viewer, is_shared

logger = logging.getLogger(__name__)
# The server's own text is shown to the administrator in full; the guidance field takes less.
MAX_SERVER_INSTRUCTIONS_CHARS = 64_000

router = APIRouter(prefix="/v1", tags=["MCP"])


def _format_mcp_response(s: Any) -> McpServerResponseModel:
    if hasattr(s, "__table__"):
        tools_data = s.tools or []
        encrypted_auth = s.encrypted_auth or {}
        api_key_enc = encrypted_auth.get("api_key")
        headers_enc = encrypted_auth.get("headers", [])
        has_oauth = bool(
            encrypted_auth.get("access_token_enc")
            or encrypted_auth.get("access_token")
            or encrypted_auth.get("oauth_client_secret")
        )
        oauth_status = (
            "connected"
            if encrypted_auth.get("access_token_enc") or encrypted_auth.get("access_token")
            else ("pending" if s.auth_type in ("oauth", "oauth2") else "none")
        )
        s_id = s.id
        s_name = s.name
        s_desc = s.description or ""
        s_transport = s.transport
        s_endpoint = s.endpoint_or_command
        s_guidance = s.guidance or ""
        s_auth_type = s.auth_type
        s_builtin = s.is_builtin
        s_status = s.status
        s_last_probed = s.last_probed
        s_scope = s.scope
        s_user_id = s.user_id
        s_team_id = s.team_id
        review = s.tool_review or {}
    else:
        tools_data = s.get("tools", [])
        encrypted_auth = s.get("encrypted_auth", {})
        api_key_enc = s.get("api_key_encrypted") or encrypted_auth.get("api_key")
        headers_enc = s.get("headers_encrypted") or encrypted_auth.get("headers", [])
        has_oauth = bool(
            s.get("oauth_client_secret_encrypted")
            or encrypted_auth.get("oauth_client_secret")
            or encrypted_auth.get("access_token_enc")
            or encrypted_auth.get("access_token")
        )
        oauth_status = (
            "connected"
            if encrypted_auth.get("access_token_enc") or encrypted_auth.get("access_token")
            else ("pending" if s.get("auth_type") in ("oauth", "oauth2") else "none")
        )
        s_id = s["id"]
        s_name = s["name"]
        s_desc = s.get("description", "")
        s_transport = s.get("transport", "stdio")
        s_endpoint = s.get("endpoint_or_command", "")
        s_guidance = s.get("guidance", "")
        s_auth_type = s.get("auth_type", "none")
        s_builtin = s.get("is_builtin", False)
        s_status = s.get("status", "connected")
        s_last_probed = s.get("last_probed", "Just now")
        s_scope = s.get("scope", "org")
        s_user_id = s.get("user_id")
        s_team_id = s.get("team_id")
        review = s.get("tool_review") or {}

    tool_items = [
        McpToolItem(
            name=t["name"] if isinstance(t, dict) else getattr(t, "name", ""),
            description=(
                t.get("description") if isinstance(t, dict) else getattr(t, "description", "")
            )
            or "",
            parameters_summary=t.get("parameters_summary")
            if isinstance(t, dict)
            else getattr(t, "parameters_summary", None),
        )
        for t in tools_data
    ]

    headers_preview = []
    for h in headers_enc:
        headers_preview.append(
            {
                "name": h["name"],
                "value": CredentialCipher.fingerprint(h["value"])
                if h.get("is_secret") and h["value"]
                else h["value"],
                "is_secret": h.get("is_secret", False),
                "member_override": h.get("member_override", False),
                "caller_provided": h.get("caller_provided", False),
            }
        )

    api_key_fp = None
    if api_key_enc:
        try:
            raw = _cipher.decrypt(api_key_enc)
            api_key_fp = CredentialCipher.fingerprint(raw)
        except Exception:
            api_key_fp = "***"

    changes = changes_view(review)
    return McpServerResponseModel(
        tool_changes=McpToolChanges.model_validate(changes) if changes else None,
        tools_truncated=bool(review.get("truncated")),
        id=s_id,
        name=s_name,
        description=s_desc,
        transport=s_transport,
        endpoint_or_command=s_endpoint,
        guidance=s_guidance,
        auth_type=s_auth_type,
        scope=s_scope,
        user_id=s_user_id,
        team_id=s_team_id,
        is_builtin=s_builtin,
        status=s_status,
        tools_count=len(tool_items),
        last_probed=s_last_probed,
        tools=tool_items,
        has_api_key=bool(api_key_enc),
        api_key_fingerprint=api_key_fp,
        headers_preview=headers_preview,
        has_oauth_secret=has_oauth,
        oauth_status=oauth_status,
        oauth_mode=str(encrypted_auth.get("oauth_mode") or "org"),
        oauth_authorization_url=encrypted_auth.get("oauth_authorization_url"),
        header_name=encrypted_auth.get("header_name"),
        header_prefix=encrypted_auth.get("header_prefix"),
        oauth_token_url=encrypted_auth.get("oauth_token_url"),
        oauth_client_id=encrypted_auth.get("oauth_client_id"),
        oauth_scopes=[str(x) for x in encrypted_auth.get("oauth_scopes") or []],
        install_command=encrypted_auth.get("install_command"),
        overridable_env=overridable_names(encrypted_auth),
        caller_values=caller_value_names(encrypted_auth),
    )


@router.get("/mcp/servers", response_model=list[McpServerResponseModel])
async def list_mcp_servers(request: Request) -> list[McpServerResponseModel]:
    """The MCP servers the caller may use: the organization's, their teams' and their own."""
    org_id, viewer = await request_viewer(request)
    user_id = viewer.user_id
    db_mgr = getattr(request.app.state, "db_manager", None)

    if db_mgr:
        async with db_mgr.session() as session:
            stmt = select(McpServerEntityModel).where(
                McpServerEntityModel.org_id == org_id,
                visible_clause(McpServerEntityModel, viewer),
            )
            res = await session.execute(stmt)
            views = [_format_mcp_response(s) for s in res.scalars().all()]
    else:
        views = [
            _format_mcp_response(s)
            for s in _mcp_servers_store.values()
            if s.get("is_builtin") or (s.get("org_id") == org_id and visible(s, viewer))
        ]
    return await _with_member_connection_status(request, org_id, user_id, views)


async def _with_member_connection_status(
    request: Request, org_id: str, user_id: str, views: list[McpServerResponseModel]
) -> list[McpServerResponseModel]:
    """For servers where every member connects their own account, report *this* member's state."""
    member_mode = [v for v in views if v.oauth_mode == "member"]
    if member_mode:
        connected = await _member_token_store(request).connected_servers(org_id, user_id)
        for view in member_mode:
            view.oauth_status = "connected" if view.id in connected else "pending"
    store = _member_token_store(request)
    for view in views:
        if view.overridable_env:
            own = await member_values(store, org_id, view.id, user_id)
            view.member_env_set = [name for name in view.overridable_env if name in own]
    return views


@router.get("/mcp/runner", response_model=McpRunnerStatus)
async def mcp_runner_status(request: Request) -> McpRunnerStatus:
    """Whether command (stdio) MCP servers can run on this installation (the MCP runner pod)."""
    org_id, _, _ = _get_request_identity(request)
    status = await runner_status(org_id)
    return McpRunnerStatus(
        configured=status.configured, available=status.available, detail=status.detail
    )


async def _org_server_auth(request: Request, org_id: str, server_id: str) -> dict[str, Any]:
    """The stored auth block of a shared (organization or team) server the caller can use,
    or 404."""
    _, viewer = await request_viewer(request)
    db_mgr = getattr(request.app.state, "db_manager", None)
    if db_mgr:
        async with db_mgr.session(tenant_org_id=org_id) as session:
            entity = (
                await session.execute(
                    select(McpServerEntityModel).where(
                        McpServerEntityModel.id == server_id,
                        McpServerEntityModel.org_id == org_id,
                        McpServerEntityModel.scope.in_(("org", "team")),
                    )
                )
            ).scalar_one_or_none()
        found = entity is not None and visible(entity, viewer)
        auth = dict(entity.encrypted_auth or {}) if entity is not None and found else None
    else:
        record = _mcp_servers_store.get(server_id)
        found = (
            record is not None
            and record.get("org_id") == org_id
            and is_shared(str(record.get("scope", "org")))
            and visible(record, viewer)
        )
        auth = dict((record or {}).get("encrypted_auth") or {}) if found else None
    if auth is None:
        raise HTTPException(status_code=404, detail="MCP server not found")
    return auth


@router.get("/mcp/servers/{server_id}/env", response_model=MemberEnvView)
async def get_member_env(server_id: str, request: Request) -> MemberEnvView:
    """The variables of an organization command server that the caller may set for themselves."""
    org_id, user_id, _ = _get_request_identity(request)
    auth = await _org_server_auth(request, org_id, server_id)
    own = await member_values(_member_token_store(request), org_id, server_id, user_id)
    defaults = {h["name"]: bool(h.get("value")) for h in auth.get("headers") or []}
    return MemberEnvView(
        variables=[
            MemberEnvVariable(name=n, has_default=defaults.get(n, False), overridden=n in own)
            for n in overridable_names(auth)
        ]
    )


@router.put("/mcp/servers/{server_id}/env", response_model=MemberEnvView)
async def put_member_env(server_id: str, body: MemberEnvUpdate, request: Request) -> MemberEnvView:
    """Set (or, with an empty value, clear) the caller's own values; they are stored encrypted."""
    org_id, user_id, roles = _get_request_identity(request)
    require_writer(roles, "change credentials")
    auth = await _org_server_auth(request, org_id, server_id)
    allowed = set(overridable_names(auth))
    unknown = sorted(set(body.values) - allowed)
    if unknown:
        raise HTTPException(
            status_code=422,
            detail=f"Not variables members may set for this server: {', '.join(unknown)}",
        )
    store = _member_token_store(request)
    encrypted = await member_values(store, org_id, server_id, user_id)
    for name, value in body.values.items():
        if value:
            encrypted[name] = _cipher.encrypt(value)
        else:
            encrypted.pop(name, None)
    await save_member_values(store, org_id, server_id, user_id, encrypted)
    await _audit_command_server(
        request, org_id, user_id, "stdio", "member values updated", server_id
    )
    return await get_member_env(server_id, request)


@router.post("/mcp/servers/validate", response_model=ValidateMcpServerResponse)
async def validate_mcp_server(
    req: ValidateMcpServerRequest,
    request: Request,
) -> ValidateMcpServerResponse:
    """Validate MCP connection and probe tools prior to saving."""
    org_id, viewer = await request_viewer(request)
    is_admin = viewer.is_org_admin

    if req.id:
        try:
            stored = await _stored_server_for_update(request, org_id, viewer, req.id)
        except HTTPException as err:
            return ValidateMcpServerResponse(
                valid=False, status="error", tools=[], error=str(err.detail)
            )
        if stored is not None:
            _keep_stored_secrets(req, stored)
    if req.transport == "stdio" and not is_admin:
        return ValidateMcpServerResponse(
            valid=False,
            status="error",
            tools=[],
            error="Only Organization Administrators are authorized to configure stdio MCP servers.",
        )

    try:
        _check_stdio_environment(req.transport, req.auth)
    except HTTPException as err:
        return ValidateMcpServerResponse(
            valid=False, status="error", tools=[], error=str(err.detail)
        )

    req_headers: dict[str, str] = {}
    if req.auth.api_key:
        hdr_name = req.auth.header_name or "Authorization"
        prefix = req.auth.header_prefix or "Bearer"
        req_headers[hdr_name] = f"{prefix} {req.auth.api_key}".strip()

    for h in req.auth.headers:
        if not h.caller_provided:
            req_headers[h.name] = h.value or ""

    status, tools_data, err_msg = await probe_and_fetch_tools(
        transport=req.transport,
        endpoint_or_command=req.endpoint_or_command,
        headers=req_headers,
        org_id=org_id,
        install_command=req.auth.install_command,
    )

    tools = [
        McpToolItem(
            name=t["name"],
            description=t.get("description", ""),
            parameters_summary=t.get("parameters_summary"),
            input_schema=t.get("input_schema"),
        )
        for t in tools_data
    ]

    sign_in = None
    if status != "connected" and not req_headers:
        sign_in = await _sign_in_offered(req.transport, req.endpoint_or_command)
    return ValidateMcpServerResponse(
        valid=(status == "connected"),
        status=NEEDS_SIGN_IN if sign_in else status,
        tools=tools,
        instructions=getattr(tools_data, "instructions", "")[:MAX_SERVER_INSTRUCTIONS_CHARS],
        error=(
            "This server signs you in with your account: save it, then sign in."
            if sign_in == "automatic"
            else "This server signs you in with your account, but its provider needs an OAuth "
            "app created by hand: enter its client ID under Advanced."
            if sign_in == "needs_client"
            else err_msg
        ),
        sign_in=sign_in,
    )


async def _sign_in_offered(transport: str, endpoint: str) -> str | None:
    """Whether a remote server that refused us advertises OAuth, and if it needs setup."""
    if transport == "stdio" or not endpoint.startswith(("http://", "https://")):
        return None
    try:
        found = await discover_mcp_oauth(endpoint)
    except McpDiscoveryError:
        return None
    return (
        "automatic" if found.registration_url or found.client_metadata_supported else "needs_client"
    )


async def _enforce_mcp_policy(
    request: Request,
    org_id: str,
    user_id: str,
    scope: str,
    transport: str,
    replacing_id: str | None,
    is_admin: bool = False,
) -> None:
    """Apply the org's MCP policy (allowed transports, per-member server cap) or raise 400/403."""
    db_mgr = getattr(request.app.state, "db_manager", None)
    policy = await effective_settings(db_mgr, org_id, "mcp")
    # Administrators register under the administrators' transports, whoever owns the server:
    # the members' list leaves command servers out, and it is not theirs to be held to.
    key = "user_allowed_transports" if scope == "user" and not is_admin else "allowed_transports"
    allowed = {_canonical_transport(t) for t in policy.get(key) or []}
    if _canonical_transport(transport) not in allowed:
        raise HTTPException(
            status_code=400,
            detail=(
                f"The '{transport}' transport is not permitted for {scope}-scoped MCP servers "
                f"by this organization (mcp.{key}: {sorted(allowed)})."
            ),
        )
    if scope != "user":
        return

    limit = int(policy.get("max_user_servers") or 0)
    if db_mgr and getattr(db_mgr, "session_factory", None):
        async with db_mgr.session(tenant_org_id=org_id) as session:
            rows = await session.execute(
                select(McpServerEntityModel.id).where(
                    McpServerEntityModel.org_id == org_id,
                    McpServerEntityModel.user_id == user_id,
                    McpServerEntityModel.scope == "user",
                )
            )
            owned = {row[0] for row in rows}
    else:
        owned = {
            sid
            for sid, rec in _mcp_servers_store.items()
            if rec.get("scope") == "user" and rec.get("user_id") == user_id
        }
    if replacing_id not in owned and len(owned) >= limit:
        raise HTTPException(
            status_code=400,
            detail=f"You have reached the organization limit of {limit} personal MCP servers.",
        )


async def _audit_command_server(
    request: Request, org_id: str, user_id: str, transport: str, action: str, server_id: str
) -> None:
    """Command servers run programs on the platform, so changes to them are recorded."""
    if transport != "stdio":
        return
    await AuditService(getattr(request.app.state, "db_manager", None)).record(
        "settings_change",
        org_id=org_id,
        actor_user_id=user_id,
        result_summary=f"command MCP server {action}",
        metadata={"domain": "mcp_command_server", "server_id": server_id, "action": action},
    )


def _check_stdio_environment(transport: str, auth: McpAuthInput) -> None:
    """What the caller of a run provides has no value here; a command server is configured with
    environment variables, nothing else."""
    for header in auth.headers:
        if header.caller_provided and header.member_override:
            raise HTTPException(
                status_code=422,
                detail=f"'{header.name}' is provided by members or by a run's caller, not both.",
            )
        if header.caller_provided:
            header.value = ""
    if transport != "stdio":
        if auth.install_command or any(h.member_override for h in auth.headers):
            raise HTTPException(
                status_code=422,
                detail="An install command and member overrides apply to command (stdio) servers only.",
            )
        return
    if auth.auth_type not in ("none", "custom_headers"):
        raise HTTPException(
            status_code=422,
            detail="A command (stdio) server takes environment variables, not request authentication.",
        )
    empty = [
        h.name for h in auth.headers if not (h.value or h.member_override or h.caller_provided)
    ]
    if empty:
        raise HTTPException(
            status_code=422,
            detail=f"No value for: {', '.join(empty)} (leave it empty only if members provide it).",
        )
    bad = [h.name for h in auth.headers if not is_valid_env_name(h.name)]
    if bad:
        raise HTTPException(
            status_code=422,
            detail=f"Not valid environment variable names (letters, digits, underscore): {', '.join(bad)}",
        )


def _authorise_registration(req: CreateMcpServerRequest, is_admin: bool) -> None:
    """Only administrators register stdio servers; who owns the server is checked with its
    owner (``owner_for_write``). A member who names no owner registers a personal server."""
    if req.scope == "org" and not is_admin and "scope" not in req.model_fields_set:
        req.scope = "user"

    if req.transport == "stdio" and not is_admin:
        raise HTTPException(
            status_code=403,
            detail="Only Organization Administrators can register stdio MCP servers for host security.",
        )


def _encrypted_auth_payload(req: CreateMcpServerRequest) -> dict[str, Any]:
    """The auth block as stored: every secret encrypted with AES-256-GCM."""
    auth = req.auth
    payload: dict[str, Any] = {
        "auth_type": auth.auth_type,
        "header_name": auth.header_name,
        "header_prefix": auth.header_prefix,
        "oauth_authorization_url": auth.oauth_authorization_url,
        "oauth_token_url": auth.oauth_token_url,
        "oauth_client_id": auth.oauth_client_id,
        "oauth_scopes": auth.oauth_scopes,
    }
    if auth.oauth_mode == "member":
        if not is_shared(req.scope) or auth.auth_type not in ("oauth", "oauth2"):
            raise HTTPException(
                status_code=422,
                detail="Per-member accounts apply to organization or team servers that use OAuth.",
            )
        payload["oauth_mode"] = "member"

    if auth.api_key:
        payload["api_key"] = _cipher.encrypt(auth.api_key)
    payload["headers"] = [
        {
            "name": header.name,
            "value": _cipher.encrypt(header.value)
            if header.is_secret and header.value
            else header.value,
            "is_secret": header.is_secret,
            "member_override": header.member_override,
            "caller_provided": header.caller_provided,
        }
        for header in auth.headers
    ]
    if auth.install_command and auth.install_command.strip():
        payload["install_command"] = auth.install_command.strip()
    if auth.oauth_client_secret:
        payload["oauth_client_secret"] = _cipher.encrypt(auth.oauth_client_secret)
    return payload


async def _stored_server_for_update(
    request: Request, org_id: str, viewer: Viewer, server_id: str
) -> dict[str, Any] | None:
    """The stored record being replaced (``None`` for a new server), after the access check.

    Done before anything is probed or decrypted: a secret kept from the stored server must
    never be sent anywhere on behalf of a caller who may not modify that server.
    """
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
            return None
        _assert_may_modify(entity, viewer)
        return {
            "endpoint_or_command": entity.endpoint_or_command,
            "transport": entity.transport,
            "auth_type": entity.auth_type,
            "encrypted_auth": dict(entity.encrypted_auth or {}),
            **owner_columns(owner_of(entity)),
        }
    record = _mcp_servers_store.get(server_id)
    if record is None or record.get("org_id") != org_id:
        return None
    _assert_may_modify(record, viewer)
    return record


def _open_secret(stored: str, is_secret: bool, server_id: str, name: str) -> str:
    """A stored value an edit leaves as it is. One that cannot be opened is said, not dropped:
    saving without it would erase it."""
    if not is_secret:
        return stored
    try:
        return _cipher.decrypt(stored)
    except Exception as err:
        logger.warning("Could not open %s of MCP server %s", name, server_id, exc_info=True)
        raise HTTPException(
            status_code=409,
            detail=(
                f"The stored value of {name} cannot be opened: the server's encryption key "
                "changed. Enter it again, or clear it."
            ),
        ) from err


def _keep_stored_secrets(
    req: CreateMcpServerRequest | ValidateMcpServerRequest, stored: dict[str, Any]
) -> None:
    """Fill a secret the edit left out (``null``) with the one already stored.

    Secrets are never sent back to the page, so an edit cannot show them; ``null`` means
    "unchanged" and an empty string means "none" (a variable members must provide). An HTTP server whose address changed keeps nothing: the old credential would
    otherwise be sent to a new host without anyone retyping it. A command server may keep its
    variables, since the administrator already chooses what runs.
    """
    previous = stored.get("encrypted_auth") or {}
    server_id = str(stored.get("id"))
    moved = req.transport != "stdio" and (
        req.endpoint_or_command != stored.get("endpoint_or_command")
        or req.transport != stored.get("transport")
    )
    if moved:
        return
    auth = req.auth
    # Another way to sign in takes over none of the old one's secrets.
    oauth = ("oauth", "oauth2")
    before_type = stored.get("auth_type")
    same = auth.auth_type == before_type or (auth.auth_type in oauth and before_type in oauth)
    if same and auth.api_key is None and previous.get("api_key"):
        auth.api_key = _open_secret(previous["api_key"], True, server_id, "the API key")
    if same and auth.oauth_client_secret is None and previous.get("oauth_client_secret"):
        secret = previous["oauth_client_secret"]
        auth.oauth_client_secret = _open_secret(secret, True, server_id, "the client secret")
    before = {h["name"]: h for h in previous.get("headers") or []}
    for header in auth.headers:
        old = before.get(header.name)
        if header.value is None and old and old.get("value"):
            is_secret = bool(old.get("is_secret"))
            header.value = _open_secret(old["value"], is_secret, server_id, header.name)


# OAuth fields set up automatically; an edit that leaves the client unchanged keeps them.
_SETTLED_OAUTH_KEYS = (
    "oauth_client_method",
    "oauth_registered_redirect_uri",
    "oauth_resource",
)
# What is known of the authorization server itself: gone once its addresses change.
_PROVIDER_KEYS = ("oauth_issuer", "oauth_iss_required", "oauth_revocation_url")


def _carry_oauth_setup(
    auth_dict: dict[str, Any], req: CreateMcpServerRequest, stored: dict[str, Any] | None
) -> None:
    """Mark a client entered by hand as such, and keep an automatic setup across an edit."""
    previous = (stored or {}).get("encrypted_auth") or {}
    entered = req.auth.oauth_client_id
    if entered and entered == previous.get("oauth_client_id"):
        moved = any(
            _differs(getattr(req.auth, key), previous.get(key))
            for key in ("oauth_authorization_url", "oauth_token_url")
        )
        for key in _SETTLED_OAUTH_KEYS + (() if moved else _PROVIDER_KEYS):
            if key in previous:
                auth_dict[key] = previous[key]
    elif entered:
        auth_dict["oauth_client_method"] = MANUAL_CLIENT


async def _discover_oauth_settings(
    req: CreateMcpServerRequest, auth_dict: dict[str, Any], request: Request
) -> None:
    """Fill in OAuth endpoints and a client when the server can describe itself.

    Nothing to type in: ask the server how to authorize (RFC 9728/8414) and set up a client
    for our public callback URL (RFC 7591 registration, or our metadata URL). A server that
    does neither keeps what was entered by hand; signing in then says what is missing.
    """
    redirect_uri = mcp_oauth_callback_url(request)
    if req.auth.auth_type not in ("oauth", "oauth2") or not needs_settling(auth_dict, redirect_uri):
        return
    try:
        settled = await settle_oauth(
            auth_dict, req.endpoint_or_command, redirect_uri, public_origin(request), _cipher
        )
    except McpDiscoveryError as err:
        logger.info("OAuth discovery for %s did not complete: %s", req.endpoint_or_command, err)
        return
    auth_dict.update(settled)


async def _tools_and_status(
    req: CreateMcpServerRequest, org_id: str, account: dict[str, Any] | None = None
) -> tuple[list[dict[str, Any]], str]:
    """The tools the caller supplied, or the ones the server reports when none were given."""
    if req.tools:
        return [tool.model_dump() for tool in req.tools], "connected"

    raw_headers: dict[str, str] = {}
    if req.auth.api_key:
        header_name = req.auth.header_name or "Authorization"
        prefix = req.auth.header_prefix or "Bearer"
        raw_headers[header_name] = f"{prefix} {req.auth.api_key}".strip()
    for header in req.auth.headers:
        if not header.caller_provided:
            raw_headers[header.name] = header.value or ""

    status, fetched_tools, _ = await probe_and_fetch_tools(
        transport=req.transport,
        endpoint_or_command=req.endpoint_or_command,
        headers=raw_headers,
        # The signed-in account, kept across the edit: without it every re-save of an OAuth
        # server probed anonymously and reported it broken.
        auth_data=account,
        org_id=org_id,
        install_command=req.auth.install_command,
    )
    return fetched_tools if fetched_tools else [], status


def _awaits_sign_in(
    req: CreateMcpServerRequest,
    auth_dict: dict[str, Any],
    stored: dict[str, Any] | None,
    reconnected: bool,
    status: str,
) -> bool:
    """An OAuth server without an account yet: its probe was refused for want of a token."""
    if req.auth.auth_type not in ("oauth", "oauth2") or status == "connected":
        return False
    if auth_dict.get("oauth_mode") == "member":
        return True
    previous = (stored or {}).get("encrypted_auth") or {}
    return reconnected or not previous.get("access_token_enc")


def _connection_changed(req: CreateMcpServerRequest, stored: dict[str, Any] | None) -> bool:
    """Whether the edit points the server somewhere else, so tokens issued for the old one must go.

    An OAuth token belongs to one server and one client; keeping it after either changed would
    present it to a party that never issued it.
    """
    # A command server has no account to disconnect; its members' own values stay.
    if stored is None or req.transport == "stdio":
        return False
    previous = stored.get("encrypted_auth") or {}
    return (
        req.endpoint_or_command != stored.get("endpoint_or_command")
        or req.transport != stored.get("transport")
        or _differs(req.auth.oauth_client_id, previous.get("oauth_client_id"))
        or _differs(req.auth.oauth_token_url, previous.get("oauth_token_url"))
    )


def _leaves_account_behind(
    req: CreateMcpServerRequest, stored: dict[str, Any] | None, owner: Owner
) -> bool:
    """Whether sharing the server more widely disconnects the account it is signed in with."""
    if stored is None or req.keep_account or not widens(owner_of(stored), owner):
        return False
    return bool((stored.get("encrypted_auth") or {}).get("access_token_enc"))


def _with_carried_account(
    auth_dict: dict[str, Any], stored: dict[str, Any] | None, keep: bool
) -> dict[str, Any]:
    """``auth_dict`` with the connected account kept: re-saving the form must not log it out."""
    carried = {
        key: value
        for key, value in (stored or {}).items()
        if keep and key in OAUTH_TOKEN_KEYS and key not in auth_dict
    }
    return {**carried, **auth_dict}


def _differs(supplied: str | None, stored: str | None) -> bool:
    """A value the edit leaves out is unchanged; only one it sets differently counts."""
    return bool(supplied) and supplied != stored


def _assert_may_modify(server: McpServerEntityModel | dict[str, Any], viewer: Viewer) -> None:
    if not manageable(server, viewer):
        raise HTTPException(status_code=403, detail="Forbidden")


def _reviewed_after(
    review: dict[str, Any] | None, tools: list[dict[str, Any]], auth: dict[str, Any]
) -> dict[str, Any]:
    """The server's tool review once it was probed; unchanged when the probe listed nothing."""
    current = dict(review or {})
    listing = stored_listing(tools)
    # Tools typed in the request, not listed by the server, have nothing to compare.
    if not listing or not isinstance(tools, ProbedTools):
        return current
    complete = not tools.truncated and not is_member_mode(auth)
    after, _ = reviewed(current, listing, complete=complete, features=tools.features)
    after["truncated"] = tools.truncated
    return after


def _points_elsewhere(req: CreateMcpServerRequest, stored: dict[str, Any] | None) -> bool:
    """Whether the edit puts another server behind this entry, whose tools are to be accepted
    anew. A command server's new command is not: an upgrade's changes are shown to accept."""
    if stored is None:
        return False
    if req.transport != stored.get("transport"):
        return True
    return req.transport != "stdio" and req.endpoint_or_command != stored.get("endpoint_or_command")


def _update_entity(
    entity: McpServerEntityModel,
    req: CreateMcpServerRequest,
    auth_dict: dict[str, Any],
    tools: list[dict[str, Any]],
    status: str,
    owner: Owner,
    keep_oauth_tokens: bool = True,
) -> None:
    entity.name = req.name
    entity.description = req.description
    entity.transport = req.transport
    entity.endpoint_or_command = req.endpoint_or_command
    entity.guidance = req.guidance
    entity.auth_type = req.auth.auth_type
    entity.encrypted_auth = _with_carried_account(
        auth_dict, entity.encrypted_auth, keep_oauth_tokens
    )
    entity.tools = tools
    entity.status = status
    entity.last_probed = _probe_timestamp()
    for column, value in owner_columns(owner).items():
        setattr(entity, column, value)
    entity.updated_at = int(time.time())


def _new_entity(
    server_id: str,
    org_id: str,
    req: CreateMcpServerRequest,
    auth_dict: dict[str, Any],
    tools: list[dict[str, Any]],
    status: str,
    owner: Owner,
) -> McpServerEntityModel:
    now = int(time.time())
    return McpServerEntityModel(
        id=server_id,
        org_id=org_id,
        **owner_columns(owner),
        name=req.name,
        description=req.description,
        transport=req.transport,
        endpoint_or_command=req.endpoint_or_command,
        guidance=req.guidance,
        auth_type=req.auth.auth_type,
        encrypted_auth=auth_dict,
        tools=tools,
        status=status,
        last_probed=_probe_timestamp(),
        is_builtin=False,
        created_at=now,
        updated_at=now,
    )


@router.post("/mcp/servers", response_model=McpServerResponseModel)
async def register_or_update_mcp_server(
    req: CreateMcpServerRequest,
    request: Request,
) -> McpServerResponseModel:
    """Register or update an MCP server, securely encrypting secrets with AES-256-GCM."""
    org_id, user_id, roles = _get_request_identity(request)
    _, viewer = await request_viewer(request)
    is_admin = viewer.is_org_admin
    _authorise_registration(req, is_admin)
    if req.scope != "org" and not await has_capability(
        getattr(request.app.state, "db_manager", None), org_id, roles, Capability.REGISTER_MCP
    ):
        raise HTTPException(
            status_code=403,
            detail="Forbidden: your role does not have the register_mcp capability",
        )
    stored = None
    if req.id:
        stored = await _stored_server_for_update(request, org_id, viewer, req.id)
        if stored is None:
            raise HTTPException(status_code=404, detail="MCP server not found")
        _keep_stored_secrets(req, stored)
    try:
        owner = await owner_for_write(
            getattr(request.app.state, "db_manager", None),
            org_id,
            viewer,
            scope=req.scope,
            team_id=req.team_id,
            current=owner_of(stored) if stored is not None else None,
            what="MCP servers",
        )
    except OwnershipError as err:
        raise err.as_http() from err
    req.scope, req.team_id = owner.scope, owner.team_id
    dropped = _leaves_account_behind(req, stored, owner)
    reconnected = dropped or _connection_changed(req, stored)
    for header in req.auth.headers:
        header.value = header.value or ""
    _check_stdio_environment(req.transport, req.auth)

    server_id = req.id or f"mcp-{uuid.uuid4().hex[:8]}"
    await _enforce_mcp_policy(
        request, org_id, user_id, req.scope, req.transport, req.id, is_admin=is_admin
    )

    auth_dict = _encrypted_auth_payload(req)
    _carry_oauth_setup(auth_dict, req, stored)
    await _discover_oauth_settings(req, auth_dict, request)
    account = None
    previous_auth = (stored or {}).get("encrypted_auth") or {}
    if not reconnected and previous_auth.get("access_token_enc"):
        account = {k: previous_auth[k] for k in OAUTH_TOKEN_KEYS if k in previous_auth}
    tools, status = await _tools_and_status(req, org_id, account)
    if dropped or _awaits_sign_in(req, auth_dict, stored, reconnected, status):
        status = NEEDS_SIGN_IN
    elif status != "connected" and caller_value_names(auth_dict):
        status = AWAITS_CALLER

    response = await _persist(
        request,
        viewer,
        server_id,
        org_id,
        req,
        auth_dict,
        tools,
        status,
        owner,
        reconnected=reconnected,
        moved=_points_elsewhere(req, stored),
    )
    if reconnected:
        await _forget_accounts(request, org_id, server_id, previous_auth)
    await _audit_command_server(request, org_id, user_id, req.transport, "registered", server_id)
    return response


async def _forget_accounts(
    request: Request, org_id: str, server_id: str, auth: dict[str, Any]
) -> None:
    """Forget every account of a server that had ``auth``, and revoke them at its provider."""
    members = _member_token_store(request)
    accounts = [auth, *await members.all_for_server(org_id, server_id)]
    await members.delete_for_server(org_id, server_id)
    await revoke(auth, accounts, _cipher)


async def _persist(
    request: Request,
    viewer: Viewer,
    server_id: str,
    org_id: str,
    req: CreateMcpServerRequest,
    auth_dict: dict[str, Any],
    tools: list[dict[str, Any]],
    status: str,
    owner: Owner,
    *,
    reconnected: bool,
    moved: bool,
) -> McpServerResponseModel:
    """Write the server, keeping what was accepted of its tools unless it ``moved``."""
    db_mgr = getattr(request.app.state, "db_manager", None)
    if not db_mgr:
        held = _mcp_servers_store.get(server_id) or {}
        previous = None if moved else held.get("tool_review")
        auth = _with_carried_account(auth_dict, held.get("encrypted_auth"), not reconnected)
        record = _store_in_memory(server_id, org_id, req, auth, tools, status, owner)
        record["tool_review"] = _reviewed_after(previous, tools, auth_dict)
        return _format_mcp_response(record)
    async with db_mgr.session() as session:
        result = await session.execute(
            select(McpServerEntityModel).where(
                McpServerEntityModel.id == server_id,
                McpServerEntityModel.org_id == org_id,
            )
        )
        entity = result.scalar_one_or_none()
        if entity:
            _assert_may_modify(entity, viewer)
            await session.refresh(entity, with_for_update=True)
            previous = None if moved else entity.tool_review
            entity.tool_review = _reviewed_after(previous, tools, auth_dict)
            _update_entity(
                entity,
                req,
                auth_dict,
                tools,
                status,
                owner,
                keep_oauth_tokens=not reconnected,
            )
        else:
            entity = _new_entity(server_id, org_id, req, auth_dict, tools, status, owner)
            entity.tool_review = _reviewed_after(None, tools, auth_dict)
            session.add(entity)
        await session.commit()
        return _format_mcp_response(entity)


def _store_in_memory(
    server_id: str,
    org_id: str,
    req: CreateMcpServerRequest,
    auth_dict: dict[str, Any],
    tools: list[dict[str, Any]],
    status: str,
    owner: Owner,
) -> dict[str, Any]:
    """The no-database fallback used by tests and single-process development."""
    previous = _mcp_servers_store.get(server_id) or {}
    if previous.get("team_id"):
        note_memory_owned(org_id, previous["team_id"], "mcp_servers", -1)
    if owner.team_id:
        note_memory_owned(org_id, owner.team_id, "mcp_servers", 1)
    record: dict[str, Any] = {
        "id": server_id,
        "org_id": org_id,
        "name": req.name,
        "description": req.description,
        "transport": req.transport,
        "endpoint_or_command": req.endpoint_or_command,
        "guidance": req.guidance,
        "auth_type": req.auth.auth_type,
        "encrypted_auth": auth_dict,
        **owner_columns(owner),
        "is_builtin": False,
        "status": status,
        "last_probed": _probe_timestamp(),
        "tools": tools,
    }
    _mcp_servers_store[server_id] = record
    return record


@router.delete("/mcp/servers/{server_id}")
async def delete_mcp_server(server_id: str, request: Request) -> dict[str, bool]:
    """Delete a registered MCP server (whoever may manage its owner)."""
    org_id, viewer = await request_viewer(request)
    db_mgr = getattr(request.app.state, "db_manager", None)

    if db_mgr:
        async with db_mgr.session() as session:
            stmt = select(McpServerEntityModel).where(
                McpServerEntityModel.id == server_id,
                McpServerEntityModel.org_id == org_id,
            )
            res = await session.execute(stmt)
            entity = res.scalar_one_or_none()
            if not entity:
                raise HTTPException(status_code=404, detail="MCP server not found")
            if entity.is_builtin:
                raise HTTPException(status_code=400, detail="Cannot delete built-in MCP server")
            _assert_may_modify(entity, viewer)
            auth = dict(entity.encrypted_auth or {})
        # Read before the server goes: its members' accounts go with it.
        await _forget_accounts(request, org_id, server_id, auth)
        async with db_mgr.session() as session:
            await session.execute(
                delete(McpServerEntityModel).where(
                    McpServerEntityModel.id == server_id, McpServerEntityModel.org_id == org_id
                )
            )
            await session.commit()
        _mcp_servers_store.pop(server_id, None)
        return {"deleted": True}

    record = _mcp_servers_store.get(server_id)
    if record is not None and record.get("org_id") == org_id:
        _assert_may_modify(record, viewer)
        if record.get("team_id"):
            note_memory_owned(org_id, record["team_id"], "mcp_servers", -1)
        del _mcp_servers_store[server_id]
        await _forget_accounts(request, org_id, server_id, dict(record.get("encrypted_auth") or {}))
        return {"deleted": True}
    raise HTTPException(status_code=404, detail="MCP server not found")


async def _probe_held_server(
    request: Request, server_id: str, org_id: str, viewer: Viewer
) -> McpServerResponseModel:
    """Probe a server of the organization that this process holds in memory."""
    user_id = viewer.user_id
    record = _mcp_servers_store.get(server_id)
    if record is None or record.get("org_id") != org_id or not visible(record, viewer):
        raise HTTPException(status_code=404, detail="MCP server not found")
    auth_data = await _with_member_account(
        request, org_id, server_id, user_id, dict(record.get("encrypted_auth") or {})
    )
    status, tools, error = await probe_and_fetch_tools(
        transport=record.get("transport", "stdio"),
        endpoint_or_command=record.get("endpoint_or_command", ""),
        headers=mcp_auth_headers(auth_data, _cipher),
        auth_data=auth_data or None,
        org_id=org_id,
        install_command=auth_data.get("install_command"),
    )
    record["status"] = _probed_status(status, error, record.get("auth_type"), auth_data)
    record["last_probed"] = _probe_timestamp()
    if tools:
        record["tools"] = tools
        record["tool_review"] = _reviewed_after(record.get("tool_review"), tools, auth_data)
    return _format_mcp_response(record)


# The servers this process is probing now: one probe of each at a time.
_probing: set[tuple[str, str]] = set()


@router.post("/mcp/servers/{server_id}/probe", response_model=McpServerResponseModel)
async def probe_mcp_server(server_id: str, request: Request) -> McpServerResponseModel:
    """Probe an MCP server and refresh its discovered tools.

    Only for a server the caller sees, and a caller who may write: probing connects with the
    server's stored credentials, and starts a command server. A server where every member signs
    in is probed with the caller's own account.
    """
    org_id, viewer = await request_viewer(request)
    _, _, roles = _get_request_identity(request)
    if not can_write(roles):
        raise HTTPException(status_code=403, detail="Forbidden: your role is read-only")
    if (org_id, server_id) in _probing:
        raise HTTPException(status_code=409, detail="This server is already being probed")
    _probing.add((org_id, server_id))
    try:
        return await _probe_server(request, server_id, org_id, viewer)
    finally:
        _probing.discard((org_id, server_id))


async def _probe_server(
    request: Request, server_id: str, org_id: str, viewer: Viewer
) -> McpServerResponseModel:
    """Read, probe, then write: no database connection is held while the server is probed."""
    db_mgr = getattr(request.app.state, "db_manager", None)
    if not db_mgr:
        return await _probe_held_server(request, server_id, org_id, viewer)
    query = select(McpServerEntityModel).where(
        McpServerEntityModel.id == server_id,
        McpServerEntityModel.org_id == org_id,
        visible_clause(McpServerEntityModel, viewer),
    )
    async with db_mgr.session(tenant_org_id=org_id) as session:
        entity = (await session.execute(query)).scalar_one_or_none()
    if not entity:
        return await _probe_held_server(request, server_id, org_id, viewer)

    auth_data = await _with_member_account(
        request, org_id, server_id, viewer.user_id, dict(entity.encrypted_auth or {})
    )
    status, tools, error = await probe_and_fetch_tools(
        transport=entity.transport,
        endpoint_or_command=entity.endpoint_or_command,
        headers=mcp_auth_headers(auth_data, _cipher),
        auth_data=auth_data,
        org_id=org_id,
        install_command=auth_data.get("install_command"),
    )
    probed = _probed_status(status, error, entity.auth_type, auth_data)
    async with db_mgr.session(tenant_org_id=org_id) as session:
        # Read again, locked: a turn may have noted a listing meanwhile.
        entity = (await session.execute(query.with_for_update())).scalar_one_or_none()
        if not entity:
            raise HTTPException(status_code=404, detail="MCP server not found")
        entity.status = probed
        entity.last_probed = _probe_timestamp()
        if tools:
            entity.tools = tools
            entity.tool_review = _reviewed_after(entity.tool_review, tools, auth_data)
        await session.commit()
        return _format_mcp_response(entity)


@router.post("/mcp/servers/{server_id}/tools/accept", response_model=McpServerResponseModel)
async def accept_mcp_tool_changes(
    server_id: str, body: AcceptMcpToolChanges, request: Request
) -> McpServerResponseModel:
    """Accept what changed tools say now, as seen (whoever may manage the server).

    A tool that changed again since is left to be looked at again. The tools added and removed
    are acknowledged.
    """
    org_id, viewer = await request_viewer(request)
    db_mgr = getattr(request.app.state, "db_manager", None)
    if db_mgr:
        async with db_mgr.session(tenant_org_id=org_id) as session:
            entity = (
                await session.execute(
                    select(McpServerEntityModel)
                    .where(
                        McpServerEntityModel.id == server_id,
                        McpServerEntityModel.org_id == org_id,
                        visible_clause(McpServerEntityModel, viewer),
                    )
                    .with_for_update()
                )
            ).scalar_one_or_none()
            if entity is None:
                raise HTTPException(status_code=404, detail="MCP server not found")
            _assert_may_modify(entity, viewer)
            entity.tool_review = accepted(entity.tool_review or {}, body.changed)
            await session.commit()
            response = _format_mcp_response(entity)
    else:
        record = _mcp_servers_store.get(server_id)
        if record is None or record.get("org_id") != org_id or not visible(record, viewer):
            raise HTTPException(status_code=404, detail="MCP server not found")
        _assert_may_modify(record, viewer)
        record["tool_review"] = accepted(record.get("tool_review") or {}, body.changed)
        response = _format_mcp_response(record)
    await AuditService(db_mgr).record(
        "settings_change",
        org_id=org_id,
        actor_user_id=viewer.user_id,
        result_summary="MCP tool changes accepted",
        metadata={"domain": "mcp_tools", "server_id": server_id, "tools": sorted(body.changed)},
    )
    return response
