"""OAuth for MCP servers: authorize, callback, per-member tokens."""

import logging
from typing import Any
from urllib.parse import urlencode

from fastapi import (
    APIRouter,
    HTTPException,
    Query,
    Request,
    Response,
)
from fastapi.responses import RedirectResponse
from mcp.client.auth.utils import validate_authorization_response_iss
from mcp.shared.auth import OAuthMetadata
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from api.auth.access import _get_request_identity
from api.auth.identity import is_production
from api.auth.origin import mcp_oauth_callback_url, public_origin
from api.auth.roles import can_write, require_writer
from api.db.models import (
    McpServerEntityModel,
)
from api.services.audit import AuditService
from api.services.mcp_accounts import account_lock, tokens_of, with_tokens
from api.services.mcp_discovery import DiscoveryError as McpDiscoveryError
from api.services.mcp_engine import (
    MCP_OAUTH_COOKIE,
    OAUTH_FLOW_TTL_SECONDS,
    OAuthAuthorization,
    create_oauth_authorization_url,
    exchange_oauth_code,
    probe_and_fetch_tools,
    store_oauth_tokens,
    take_oauth_state,
)
from api.services.mcp_member_tokens import is_member_mode
from api.services.mcp_oauth_setup import (
    CLIENT_METADATA_PATH,
    client_metadata_document,
    needs_settling,
    settle_oauth,
)
from api.services.mcp_review import record_listing
from api.services.mcp_revocation import revoke_replaced
from api.services.mcp_runtime import ProbedTools, stored_listing
from api.services.mcp_turn import (
    _cipher,
    _load_mcp_auth,
    _mcp_servers_store,
    _member_token_store,
    _probe_timestamp,
    _probed_status,
)
from api.services.ownership import owner_of
from api.services.teams import viewer_for
from specifications.interfaces.ownership import (
    Owner,
    Viewer,
    can_manage,
    can_see,
    is_shared,
)

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/v1", tags=["MCP"])
# A provider's own words for refusing a sign-in are shown, never a page of them.
_MAX_REFUSAL_CHARS = 200


def _may_authorize_mcp(
    owner: Owner, viewer: Viewer, roles: list[str], member_mode: bool = False
) -> bool:
    """Who may connect an account to a server.

    The token becomes that server's credential for everyone who can use it, so an organization
    or team server is authorized by those who manage it only, and a personal one by its owner.
    A shared server in member mode is the exception: everyone who can use it connects their
    own account, whose tokens are kept per member and never shared.
    """
    if is_shared(owner.scope) and member_mode:
        return can_write(roles) and can_see(viewer, owner)
    if is_shared(owner.scope):
        return can_manage(viewer, owner)
    return owner.user_id == viewer.user_id


async def _build_mcp_authorization_url(server_id: str, request: Request) -> OAuthAuthorization:
    """Build the RFC 9728 / PKCE authorization redirect URL for an MCP server."""
    org_id, user_id, roles = _get_request_identity(request)
    require_writer(roles, "connect an account")
    redirect_uri = mcp_oauth_callback_url(request)

    db_mgr = getattr(request.app.state, "db_manager", None)
    auth_config: dict[str, Any] = {}
    owner = Owner("org")

    if db_mgr:
        async with db_mgr.session(tenant_org_id=org_id) as session:
            res = await session.execute(
                select(McpServerEntityModel).where(
                    McpServerEntityModel.id == server_id,
                    McpServerEntityModel.org_id == org_id,
                )
            )
            entity = res.scalar_one_or_none()
            if entity:
                auth_config = dict(entity.encrypted_auth or {})
                auth_config["endpoint_or_command"] = entity.endpoint_or_command
                owner = owner_of(entity)
    else:
        rec = _mcp_servers_store.get(server_id)
        if rec and rec.get("org_id") == org_id:
            auth_config = dict(rec.get("encrypted_auth") or {})
            auth_config["endpoint_or_command"] = rec.get("endpoint_or_command", "")
            owner = owner_of(rec)

    if not auth_config:
        raise HTTPException(status_code=404, detail="MCP server not found")
    member_mode = is_shared(owner.scope) and is_member_mode(auth_config)
    viewer = await viewer_for(db_mgr, org_id, user_id, roles)
    if not _may_authorize_mcp(owner, viewer, roles, member_mode):
        raise HTTPException(
            status_code=403, detail="You are not allowed to connect an account to this server."
        )
    if needs_settling(auth_config, redirect_uri):
        # The server's own OAuth description (RFC 9728/8414) and a client set up for this
        # callback URL (RFC 7591, or our metadata URL); nothing is typed in on either side.
        auth_config = await _discover_and_persist_mcp_oauth(
            request, server_id, org_id, auth_config, redirect_uri
        )
    return create_oauth_authorization_url(
        server_id=server_id,
        user_id=user_id,
        auth_config=auth_config,
        redirect_uri=redirect_uri,
        org_id=org_id,
        member_mode=member_mode,
    )


async def _discover_and_persist_mcp_oauth(
    request: Request,
    server_id: str,
    org_id: str,
    auth_config: dict[str, Any],
    redirect_uri: str,
) -> dict[str, Any]:
    """Fill in a connector's OAuth endpoints and client from the server's own metadata."""
    endpoint = str(auth_config.get("endpoint_or_command", ""))
    try:
        updated = await settle_oauth(
            auth_config, endpoint, redirect_uri, public_origin(request), _cipher
        )
    except McpDiscoveryError as err:
        if auth_config.get("oauth_authorization_url") and auth_config.get("oauth_client_id"):
            # Set up before the callback URL was recorded and not rediscoverable: keep it.
            logger.info("Keeping the existing OAuth setup of %s: %s", server_id, err)
            return auth_config
        raise HTTPException(status_code=400, detail=str(err)) from err

    db_mgr = getattr(request.app.state, "db_manager", None)
    persisted = {k: v for k, v in updated.items() if k != "endpoint_or_command"}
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
            if entity is not None:
                entity.encrypted_auth = {**(entity.encrypted_auth or {}), **persisted}
    else:
        record = _mcp_servers_store.get(server_id)
        if record is not None:
            record["encrypted_auth"] = {**(record.get("encrypted_auth") or {}), **persisted}
    return updated


def _set_mcp_oauth_cookie(response: Response, authorization: OAuthAuthorization) -> None:
    response.set_cookie(
        key=MCP_OAUTH_COOKIE,
        value=authorization.cookie_value,
        max_age=OAUTH_FLOW_TTL_SECONDS,
        httponly=True,
        secure=is_production(),
        samesite="lax",
        path="/",
    )


@router.get(CLIENT_METADATA_PATH.removeprefix("/v1"))
async def mcp_oauth_client_metadata(request: Request) -> dict[str, Any]:
    """Majordome's OAuth client metadata, for authorization servers that accept a URL as the
    client ID (no registration on the provider's side). Public: it holds no secret."""
    return client_metadata_document(public_origin(request), mcp_oauth_callback_url(request))


@router.post("/mcp/servers/{server_id}/oauth/authorize")
async def authorize_mcp_server_oauth(
    server_id: str,
    request: Request,
    response: Response,
) -> dict[str, str]:
    """Generate RFC 9728 / PKCE authorization redirect URL for an MCP server."""
    try:
        authorization = await _build_mcp_authorization_url(server_id, request)
    except HTTPException:
        raise
    except Exception as err:
        raise HTTPException(status_code=400, detail=str(err)) from err
    _set_mcp_oauth_cookie(response, authorization)
    return {"authorization_url": authorization.url}


@router.get("/mcp/servers/{server_id}/oauth/authorize")
async def authorize_mcp_server_oauth_redirect(
    server_id: str,
    request: Request,
) -> RedirectResponse:
    """Browser-friendly GET that redirects the user to the provider's consent screen."""
    try:
        authorization = await _build_mcp_authorization_url(server_id, request)
    except HTTPException:
        raise
    except Exception as err:
        raise HTTPException(status_code=400, detail=str(err)) from err
    redirect = RedirectResponse(url=authorization.url)
    _set_mcp_oauth_cookie(redirect, authorization)
    return redirect


def _client_secret(auth: dict[str, Any]) -> str | None:
    sealed = auth.get("oauth_client_secret")
    return _cipher.decrypt(sealed) if sealed else None


async def _finish_member_oauth(
    request: Request,
    server_id: str,
    org_id: str,
    user_id: str,
    roles: list[str],
    code: str,
    state_data: dict[str, Any],
) -> dict[str, Any]:
    """Store the returning member's own tokens for a shared server (member mode).

    Returns the server's auth with those tokens, for this request only.
    """
    auth_dict, owner = await _load_mcp_auth(request, org_id, server_id)
    if not is_shared(owner.scope) or not is_member_mode(auth_dict):
        raise PermissionError("This server is not in per-member mode.")
    viewer = await viewer_for(
        getattr(request.app.state, "db_manager", None), org_id, user_id, roles
    )
    if not _may_authorize_mcp(owner, viewer, roles, member_mode=True):
        raise PermissionError("You may not connect an account to this server.")
    tokens: dict[str, Any] = {}
    store_oauth_tokens(
        tokens, await exchange_oauth_code(code, state_data, _client_secret(auth_dict))
    )
    store = _member_token_store(request)
    replaced = await store.get(org_id, server_id, user_id) or {}
    await store.put(org_id, server_id, user_id, tokens)
    await revoke_replaced(auth_dict, replaced, tokens, _cipher)
    return {**auth_dict, **tokens}


async def _finish_server_oauth(
    request: Request,
    server_id: str,
    org_id: str,
    user_id: str,
    roles: list[str],
    code: str,
    state_data: dict[str, Any],
) -> dict[str, Any]:
    """Store the tokens on the server itself, as its credential for everyone who uses it.

    Only the new account's tokens are kept: a refresh token left from the previous account
    would bring that account back at the next renewal.
    """
    db_mgr = getattr(request.app.state, "db_manager", None)
    viewer = await viewer_for(db_mgr, org_id, user_id, roles)
    auth, owner = await _load_mcp_auth(request, org_id, server_id)
    if not _may_authorize_mcp(owner, viewer, roles):
        raise PermissionError("You may not connect an account to this server.")
    tokens: dict[str, Any] = {}
    store_oauth_tokens(tokens, await exchange_oauth_code(code, state_data, _client_secret(auth)))
    stored, replaced = await _replace_server_account(db_mgr, org_id, server_id, tokens)
    await revoke_replaced(auth, replaced, tokens, _cipher)
    return stored


async def _replace_server_account(
    db_mgr: Any, org_id: str, server_id: str, tokens: dict[str, Any]
) -> tuple[dict[str, Any], dict[str, Any]]:
    """The server's auth holding ``tokens``, and the account they took the place of."""
    async with account_lock(org_id, server_id, None):
        if db_mgr is None:
            record = _mcp_servers_store[server_id]
            replaced = tokens_of(record.get("encrypted_auth") or {})
            record["encrypted_auth"] = with_tokens(record.get("encrypted_auth") or {}, tokens)
            return dict(record["encrypted_auth"]), replaced
        async with db_mgr.session(tenant_org_id=org_id) as session:
            entity = await _server_entity(session, org_id, server_id, locked=True)
            if entity is None:
                raise LookupError("MCP server not found")
            replaced = tokens_of(dict(entity.encrypted_auth or {}))
            stored = with_tokens(dict(entity.encrypted_auth or {}), tokens)
            entity.encrypted_auth = stored
            await session.commit()
        return stored, replaced


async def _server_entity(
    session: AsyncSession, org_id: str, server_id: str, *, locked: bool = False
) -> McpServerEntityModel | None:
    query = select(McpServerEntityModel).where(
        McpServerEntityModel.id == server_id,
        McpServerEntityModel.org_id == org_id,
    )
    result = await session.execute(query.with_for_update() if locked else query)
    return result.scalar_one_or_none()


async def _probe_with(
    server: McpServerEntityModel | dict[str, Any], org_id: str, account: dict[str, Any]
) -> tuple[dict[str, Any], str | None]:
    """The fields a probe with ``account`` sets on the server, and why it listed no tools."""

    def field(name: str) -> Any:
        return server.get(name) if isinstance(server, dict) else getattr(server, name, None)

    status, tools, error = await probe_and_fetch_tools(
        transport=str(field("transport") or ""),
        endpoint_or_command=str(field("endpoint_or_command") or ""),
        auth_data=account,
        org_id=org_id,
    )
    probed: dict[str, Any] = {
        "status": _probed_status(status, error, field("auth_type"), account),
        "last_probed": _probe_timestamp(),
    }
    if tools:
        probed["tools"] = tools
    if status == "connected":
        return probed, None
    return probed, error or f"the server is {status}"


async def _list_tools_after_sign_in(
    request: Request, org_id: str, server_id: str, account: dict[str, Any]
) -> str | None:
    """Fetch and store the server's tools with the account just connected.

    Returns why that failed: the sign-in itself succeeded and is kept either way.
    """
    db_mgr = getattr(request.app.state, "db_manager", None)
    if db_mgr is None:
        record = _mcp_servers_store[server_id]
        probed, problem = await _probe_with(record, org_id, account)
        record.update(probed)
        await _review_listing(None, org_id, server_id, record.get("encrypted_auth"), probed)
        return problem
    async with db_mgr.session(tenant_org_id=org_id) as session:
        entity = await _server_entity(session, org_id, server_id)
        if entity is None:
            raise LookupError("MCP server not found")
        server = {
            "transport": entity.transport,
            "endpoint_or_command": entity.endpoint_or_command,
            "auth_type": entity.auth_type,
        }
        auth = dict(entity.encrypted_auth or {})
    # Probed outside the session: a slow server must not hold a database connection.
    probed, problem = await _probe_with(server, org_id, account)
    async with db_mgr.session(tenant_org_id=org_id) as session:
        entity = await _server_entity(session, org_id, server_id)
        if entity is not None:
            for name, value in probed.items():
                setattr(entity, name, value)
            await session.commit()
    await _review_listing(db_mgr, org_id, server_id, auth, probed)
    return problem


async def _review_listing(
    db_mgr: Any,
    org_id: str,
    server_id: str,
    auth: dict[str, Any] | None,
    probed: dict[str, Any],
) -> None:
    """Note what a sign-in listed, so that what says something else later is seen."""
    tools = probed.get("tools")
    if not isinstance(tools, ProbedTools):
        return
    await record_listing(
        db_mgr,
        _mcp_servers_store,
        org_id,
        server_id,
        stored_listing(tools),
        complete=not tools.truncated and not is_member_mode(auth or {}),
        truncated=tools.truncated,
        features=tools.features,
    )


def _check_answer(state_data: dict[str, Any], iss: str | None, code: str, refusal: str) -> None:
    """The provider's answer to a sign-in comes from it, and grants a code."""
    if issuer := state_data.get("issuer"):
        metadata = OAuthMetadata.model_validate(
            {
                "issuer": issuer,
                "authorization_endpoint": issuer,
                "token_endpoint": issuer,
                "authorization_response_iss_parameter_supported": state_data.get("iss_required"),
            }
        )
        validate_authorization_response_iss(iss, metadata)
    if refusal or not code:
        reason = refusal[:_MAX_REFUSAL_CHARS] or "no authorization code came back"
        raise ValueError(f"The sign-in was not completed: {reason}")


@router.get("/mcp/oauth/callback")
async def mcp_oauth_callback(
    request: Request,
    state: str = Query(default=""),
    code: str = Query(default=""),
    error: str = Query(default=""),
    error_description: str = Query(default=""),
    iss: str | None = Query(default=None),
) -> RedirectResponse:
    """Exchange the PKCE code for tokens, store them encrypted and list the server's tools.

    The state was minted for one authenticated member of one organization; the callback
    must come from that same member, or a forwarded link could bind the attacker's account
    to the victim's server (or the reverse). A sign-in whose tools cannot be listed lands on
    ``status=no_tools`` with the reason, rather than a success with no tools.
    """
    org_id, user_id, roles = _get_request_identity(request)
    server_id = ""
    try:
        state_data = take_oauth_state(state, request.cookies.get(MCP_OAUTH_COOKIE))
        server_id = state_data["server_id"]
        if state_data.get("user_id") != user_id or state_data.get("org_id") != org_id:
            raise PermissionError("This authorization was started by a different account.")
        _check_answer(state_data, iss, code, error_description or error)

        finish = _finish_member_oauth if state_data.get("member_mode") else _finish_server_oauth
        account = await finish(request, server_id, org_id, user_id, roles, code, state_data)
        # A GET, so the audit trail of the changing routes does not see it.
        await AuditService(getattr(request.app.state, "db_manager", None)).record(
            "credential_change",
            org_id=org_id,
            actor_user_id=user_id,
            result_summary="MCP server account connected",
            metadata={"server_id": server_id, "shared": not state_data.get("member_mode")},
        )
        problem = await _list_tools_after_sign_in(request, org_id, server_id, account)

        outcome = {"status": "connected", "server_id": server_id}
        if problem is not None:
            logger.warning("Signed in to MCP server %s but listed no tools: %s", server_id, problem)
            outcome = {"status": "no_tools", "server_id": server_id, "error": problem}
        done = RedirectResponse(url=f"/settings/mcp?{urlencode(outcome)}")
        done.delete_cookie(MCP_OAUTH_COOKIE, path="/")
        return done
    except Exception as err:
        logger.error("MCP OAuth callback failed: %s", err)
        # The reason is shown to the member; it never contains token material.
        return RedirectResponse(
            url=f"/settings/mcp?{urlencode({'status': 'error', 'error': str(err)})}"
        )
