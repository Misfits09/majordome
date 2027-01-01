"""Single source of truth for resolving the caller's identity.

Every HTTP route, the auth middleware and the WebSocket endpoint resolve the caller
through :func:`resolve_identity`. Nothing else may read tenant headers or invent a
default identity.

Precedence: identity already attached by the middleware, then tenant headers (only when
a trusted proxy or the explicit development bypass is enabled), then credentials
(signed session token or cookie, OIDC bearer JWT), then the
development fallback identity (development bypass only). Anything else is anonymous.

A personal API token needs a database lookup, and an OpenID Connect bearer token the provider's
keys and a membership, so this synchronous resolver ignores both: ``attach_api_token_identity``
verifies them first and attaches the identity, which every later call then returns.
"""

from __future__ import annotations

import hmac
import logging
import os
from typing import TYPE_CHECKING

from starlette.requests import HTTPConnection

from api.auth.api_tokens import SCIM_TOKEN_PREFIX, ApiTokens, is_api_token
from api.auth.context import RequestContext
from api.auth.jwt_validator import JWTValidationError, JWTValidator
from api.auth.oidc_bearer import oidc_member
from api.auth.roles import expand_roles
from api.auth.session_manager import extract_session_context, verify_session_token

if TYPE_CHECKING:
    from api.db.session import DatabaseSessionManager

logger = logging.getLogger(__name__)

_TRUTHY = ("true", "1", "yes")
_DEV_ROLES = ["admin"]


def _flag(name: str) -> bool:
    return os.getenv(name, "").strip().lower() in _TRUTHY


def is_production() -> bool:
    return os.getenv("ENVIRONMENT", "").strip().lower() == "production"


def dev_identity_enabled() -> bool:
    """Anonymous development identity; never honoured in production."""
    return _flag("DEV_AUTH_BYPASS") and not is_production()


def trust_proxy_headers() -> bool:
    """Whether ``X-Tenant-*`` / ``X-User-Role`` headers may establish identity.

    Only safe when every request arrives through a proxy that strips and re-sets them.
    """
    return _flag("MAJORDOME_TRUST_PROXY_HEADERS")


PROXY_SECRET_HEADER = "X-Majordome-Proxy-Secret"


def _from_identity_proxy(conn: HTTPConnection) -> bool:
    """Whether the request is the authenticating proxy's: it carries the proxy's secret, or comes
    from a listed address. ``*`` lists every one."""
    from api.services.client_address import from_listed_proxy  # it imports this module

    secret = os.getenv("MAJORDOME_PROXY_SECRET", "")
    sent = conn.headers.get(PROXY_SECRET_HEADER, "")
    if secret and hmac.compare_digest(sent.encode(), secret.encode()):
        return True
    listed = os.getenv("MAJORDOME_IDENTITY_PROXIES", "").strip()
    return listed == "*" or from_listed_proxy(conn, listed)


def _header_context(conn: HTTPConnection) -> RequestContext | None:
    if not (dev_identity_enabled() or (trust_proxy_headers() and _from_identity_proxy(conn))):
        return None
    user_id = conn.headers.get("X-Tenant-User-Id")
    if not user_id:
        return None
    raw_role = conn.headers.get("X-User-Role") or "member"
    roles = expand_roles([role.strip() for role in raw_role.split(",") if role.strip()])
    org_id = conn.headers.get("X-Tenant-Org-Id") or "default_org"
    return RequestContext(
        user_id=user_id, org_id=org_id, email=f"{user_id}@{org_id}.internal", roles=roles
    )


def _bearer_context(token: str, validator: JWTValidator | None) -> RequestContext | None:
    if is_api_token(token):
        return None
    signed = verify_session_token(token)
    if signed is not None or validator is None:
        return signed
    try:
        return validator.validate_token(token)
    except JWTValidationError as err:
        logger.warning("Rejected bearer token: %s", err)
        return None


def _credential_context(
    conn: HTTPConnection, validator: JWTValidator | None
) -> RequestContext | None:
    auth_header = conn.headers.get("Authorization", "")
    if auth_header.startswith("Bearer "):
        return _bearer_context(auth_header[7:].strip(), validator)
    return extract_session_context(conn)


def _dev_context(conn: HTTPConnection) -> RequestContext | None:
    if not dev_identity_enabled():
        return None
    org_id = conn.headers.get("X-Tenant-Org-Id") or "default_org"
    raw_role = conn.headers.get("X-User-Role")
    roles = expand_roles([r.strip() for r in raw_role.split(",")] if raw_role else _DEV_ROLES)
    return RequestContext(
        user_id="dev_user", org_id=org_id, email="dev@majordome.internal", roles=roles
    )


def resolve_identity(
    conn: HTTPConnection, validator: JWTValidator | None = None
) -> RequestContext | None:
    """Return the authenticated caller, or ``None`` when the request is anonymous."""
    attached = getattr(conn.state, "context", None)
    if isinstance(attached, RequestContext):
        return attached
    return _header_context(conn) or _credential_context(conn, validator) or _dev_context(conn)


def resolve_token_identity(token: str) -> RequestContext | None:
    """Identity for a session token passed outside headers (WebSocket ``?token=``)."""
    return _bearer_context(token, None) if token else None


async def attach_api_token_identity(
    conn: HTTPConnection, db_mgr: DatabaseSessionManager | None, token: str = ""
) -> None:
    """Verify a personal API token or an OpenID Connect token (the ``Authorization`` header, else
    ``token``) and attach the member it acts as to the connection. Tenant headers keep their
    precedence."""
    if isinstance(getattr(conn.state, "context", None), RequestContext) or _header_context(conn):
        return
    context = await token_member(_bearer_of(conn) or token, db_mgr)
    if context is not None:
        conn.state.context = context


def _bearer_of(conn: HTTPConnection) -> str:
    auth_header = conn.headers.get("Authorization", "")
    return auth_header[7:].strip() if auth_header.startswith("Bearer ") else ""


async def token_member(raw: str, db_mgr: DatabaseSessionManager | None) -> RequestContext | None:
    """The member a personal API token or an OpenID Connect token acts as now."""
    if is_api_token(raw):
        return await ApiTokens(db_mgr).authenticate(raw)
    # What provisions an organization is nobody's sign-in, and no identity provider's token.
    if not raw or raw.startswith(SCIM_TOKEN_PREFIX) or verify_session_token(raw) is not None:
        return None
    return await oidc_member(raw, db_mgr)


async def verify_api_token(
    conn: HTTPConnection, db_mgr: DatabaseSessionManager | None, token: str = ""
) -> RequestContext | None:
    """The member the connection's personal API token acts as now; ``None`` without a valid one."""
    raw = _bearer_of(conn) or token
    return await ApiTokens(db_mgr).authenticate(raw) if is_api_token(raw) else None
