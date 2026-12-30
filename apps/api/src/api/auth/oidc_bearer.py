"""An OpenID Connect token sent to the API as a bearer token.

The provider vouches for who sends it; what they may do here is their membership, as for a
session. Without an audience the token may have been issued to any other application of the
provider, so none is accepted. ``OIDC_BEARER_TRUST_CLAIMS`` restores the earlier rule: the
organization and roles the token claims, and no audience needed.
"""

from __future__ import annotations

import logging
import os
from functools import lru_cache
from typing import TYPE_CHECKING, Any

import anyio

from api.auth.context import RequestContext
from api.auth.jwt_validator import JWTValidationError, JWTValidator
from api.auth.roles import with_live_roles
from api.auth.sign_in_admission import IdpIdentity, find_person, named_after
from api.auth.sso_policy import map_org

if TYPE_CHECKING:
    from api.db.session import DatabaseSessionManager

logger = logging.getLogger(__name__)

_CONFIGURATION = ("OIDC_JWKS_URL", "OIDC_PUBLIC_KEY", "OIDC_ISSUER", "OIDC_AUDIENCE")
# A slow provider holds these threads, never those the rest of the API shares.
_KEY_FETCHES = 4
_ORG_CLAIMS = ("org_id", "tenant_org_id", "custom:org_id", "organization")


def claims_trusted() -> bool:
    return os.getenv("OIDC_BEARER_TRUST_CLAIMS", "").strip().lower() in ("true", "1", "yes")


@lru_cache(maxsize=1)
def _validator(
    trusted: bool, jwks_url: str, public_key: str, issuer: str, audience: str
) -> JWTValidator | None:
    """One validator for the configuration: it keeps the provider's keys between requests."""
    keys = bool(jwks_url or public_key)
    if not (keys or issuer):
        return None
    if not audience and not (keys and trusted):
        if keys:
            logger.warning(
                "OIDC bearer tokens are refused: set OIDC_AUDIENCE to the audience they must "
                "have been issued for."
            )
        return None
    return JWTValidator(jwks_url, public_key, issuer, audience)


@lru_cache(maxsize=1)
def _limiter() -> anyio.CapacityLimiter:
    return anyio.CapacityLimiter(_KEY_FETCHES)


async def oidc_member(raw: str, db_mgr: DatabaseSessionManager | None) -> RequestContext | None:
    """The member the token's subject is, with the role they hold now; ``None`` when the token
    is not valid here or they are not a member of its organization."""
    validator = _validator(claims_trusted(), *(os.getenv(name, "") for name in _CONFIGURATION))
    if validator is None:
        return None
    try:
        claims = await anyio.to_thread.run_sync(validator.validated_claims, raw, limiter=_limiter())
        if claims_trusted() or db_mgr is None or db_mgr.session_factory is None:
            return validator.claimed_identity(claims)
    except JWTValidationError as err:
        logger.warning("Rejected bearer token: %s", err)
        return None
    return await _member(claims, db_mgr)


async def _member(claims: dict[str, Any], db_mgr: DatabaseSessionManager) -> RequestContext | None:
    subject = str(claims.get("sub") or "")
    if not subject:
        return None
    issuer = str(claims.get("iss") or "").rstrip("/")
    claimed = next((str(claims[name]) for name in _ORG_CLAIMS if claims.get(name)), None)
    org_id = map_org(str(claims.get("email") or ""), claimed)
    async with db_mgr.session(tenant_org_id=org_id) as session:
        person = await find_person(
            session, "", "", IdpIdentity(issuer, subject, named_after(subject))
        )
    if person is None:
        logger.warning("Rejected bearer token: its subject never signed in here")
        return None
    member = RequestContext(
        user_id=person.id,
        org_id=org_id,
        email=person.email,
        name=person.name,
        roles=[],
        source="oidc",
    )
    return await with_live_roles(member, db_mgr)
