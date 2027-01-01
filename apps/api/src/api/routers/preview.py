"""Live preview of an app running inside a session's sandbox.

``POST /v1/sessions/{id}/preview`` mints a link for one port, for who may work in the session.
The link is served by ``/v1/preview/<token>/...``, which needs no cookie: the token is the
capability, and each request checks that its person may still work in the session. The
content is the agent's own output and therefore untrusted, so every response is sent with a
``sandbox`` content-security-policy (an opaque origin, no access to the cockpit's cookies or
storage) and the cockpit embeds it in a sandboxed iframe without ``allow-same-origin``.
"""

from __future__ import annotations

import asyncio
import logging
from urllib.parse import quote

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel, Field
from sandbox_driver.loopback_http import (
    MAX_PORT,
    MIN_PORT,
    LoopbackError,
    quoted_target,
    request_loopback,
)
from starlette.datastructures import State

from api.auth import preview_token
from api.auth.access import _check_session_access, _get_request_identity, session_for_caller
from api.auth.api_tokens import MEMBER_TOKEN_SOURCE
from api.auth.context import RequestContext
from api.auth.identity import resolve_identity
from api.auth.roles import with_live_roles
from api.db.session import current_tenant_org_id
from api.services.preview_rewrite import rewrite_css, rewrite_html, rewrite_location
from api.services.teams import bind_caller_teams
from specifications.interfaces.sandbox import SandboxDriverProtocol, SandboxStatus
from specifications.interfaces.session import SessionStoreProtocol

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/v1", tags=["Preview"])

MAX_RESPONSE_BYTES = 8 * 1024 * 1024
MAX_REQUEST_BODY = 64 * 1024
# Each proxied request runs commands in the sandbox; bound how many run at once per process.
_gate = asyncio.Semaphore(8)

_FORWARDED_REQUEST_HEADERS = ("accept", "accept-language", "content-type")
_FORWARDED_RESPONSE_HEADERS = ("content-type", "cache-control", "etag", "last-modified", "location")
_SANDBOX_CSP = "sandbox allow-scripts allow-forms allow-popups allow-modals"


class PreviewRequest(BaseModel):
    port: int = Field(..., ge=MIN_PORT, le=MAX_PORT, description="A port the app listens on")


class PreviewLink(BaseModel):
    url: str = Field(..., description="Relative URL to embed; valid until expires_at")
    port: int
    expires_at: int


@router.post("/sessions/{session_id}/preview", response_model=PreviewLink)
async def create_preview_link(
    session_id: str, body: PreviewRequest, request: Request
) -> PreviewLink:
    """A link to what the session's sandbox serves on a port. It takes write access to the
    session: the link sends requests of any method into the sandbox."""
    record, user_id = await session_for_caller(request, session_id, write=True)
    _, _, roles = _get_request_identity(request)
    identity = resolve_identity(request)
    token, expires_at = preview_token.mint(
        session_id,
        record.tenant_org_id,
        user_id,
        body.port,
        roles=tuple(roles),
        source=identity.source if identity else "session",
        session_version=identity.session_version if identity else 0,
    )
    return PreviewLink(url=f"/v1/preview/{token}/", port=body.port, expires_at=expires_at)


async def _require_access(state: State, grant: preview_token.PreviewGrant) -> None:
    """403 once the link's person may no longer work in the session (unshared, removed from
    it or their team, made a viewer), 404 once it is gone."""
    db_mgr = getattr(state, "db_manager", None)
    # A link made with a personal API token follows its member's present role, like a bearer:
    # no sign-in stands behind it that could have been ended.
    source = "oidc" if grant.source == MEMBER_TOKEN_SOURCE else grant.source
    person = RequestContext(
        user_id=grant.user_id,
        org_id=grant.org_id,
        email="",
        roles=list(grant.roles),
        source=source,
        session_version=grant.session_version,
    )
    # The route is outside the authentication middleware, which binds the tenant otherwise.
    tenant = current_tenant_org_id.set(grant.org_id)
    try:
        store: SessionStoreProtocol = state.session_store
        record = await store.get_session(grant.session_id, include_history=False)
        if record is None or record.tenant_org_id != grant.org_id:
            raise HTTPException(status_code=404, detail="Session not found")
        live = await with_live_roles(person, db_mgr)
        await bind_caller_teams(db_mgr, grant.org_id, grant.user_id)
        roles = live.roles if live is not None else []
        _check_session_access(record, grant.user_id, roles, require_write=True)
    finally:
        current_tenant_org_id.reset(tenant)


@router.api_route(
    "/preview/{token}/{path:path}",
    methods=["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    include_in_schema=False,
)
async def serve_preview(token: str, path: str, request: Request) -> Response:
    try:
        grant = preview_token.verify(token)
    except ValueError as err:
        raise HTTPException(status_code=401, detail=str(err)) from err

    await _require_access(request.app.state, grant)

    driver: SandboxDriverProtocol | None = getattr(request.app.state, "sandbox_driver", None)
    if driver is None or await driver.get_status(grant.session_id) != SandboxStatus.RUNNING:
        raise HTTPException(
            status_code=409, detail="The sandbox is not running; send a message to start it."
        )
    body = await request.body()
    if len(body) > MAX_REQUEST_BODY:
        raise HTTPException(status_code=413, detail="Request body too large")
    # The path as it was sent: ``path`` is decoded, and an app tells ``%2F`` from ``/``.
    sent = request.scope.get("raw_path") or b""
    _, found, rest = sent.partition(f"{token}/".encode())
    raw = b"/" + (rest if found else quote(path).encode())
    target = quoted_target(raw, request.scope["query_string"])
    forwarded = {
        name: request.headers[name]
        for name in _FORWARDED_REQUEST_HEADERS
        if name in request.headers
    }
    try:
        async with _gate:
            upstream = await request_loopback(
                driver,
                grant.session_id,
                grant.port,
                target,
                method=request.method,
                headers=forwarded,
                body=body,
                max_response_bytes=MAX_RESPONSE_BYTES,
            )
    except LoopbackError as err:
        raise HTTPException(status_code=502, detail=str(err)) from err
    except Exception as err:
        logger.warning("Preview request failed for %s: %s", grant.session_id, err)
        raise HTTPException(status_code=502, detail="The preview could not be fetched") from err

    prefix = f"/v1/preview/{token}/"
    content_type = upstream.headers.get("content-type", "application/octet-stream")
    payload = upstream.body
    media = content_type.split(";", 1)[0].strip().lower()
    if media in ("text/html", "application/xhtml+xml"):
        payload = rewrite_html(payload.decode("utf-8", errors="replace"), prefix).encode()
    elif media == "text/css":
        payload = rewrite_css(payload.decode("utf-8", errors="replace"), prefix).encode()

    headers = {n: upstream.headers[n] for n in _FORWARDED_RESPONSE_HEADERS if n in upstream.headers}
    if "location" in headers:
        headers["location"] = rewrite_location(headers["location"], prefix, grant.port)
    headers.update(
        {
            "content-security-policy": _SANDBOX_CSP,
            "x-content-type-options": "nosniff",
            "referrer-policy": "no-referrer",
            "cache-control": "no-store",
        }
    )
    return Response(
        content=payload if request.method != "HEAD" else b"",
        status_code=upstream.status,
        headers=headers,
    )
