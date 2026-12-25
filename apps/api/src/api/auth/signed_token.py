"""The one place that signs and reads the platform's own HS256 tokens.

They share one secret (``SESSION_SECRET``), so the signature alone only proves that the platform
issued a token, not what for: a sandbox's git credential or an OAuth state would pass for a
sign-in. Every token therefore names its purpose, and a reader asks for exactly one.
"""

from __future__ import annotations

import os
from enum import StrEnum
from typing import Any

import jwt

DEFAULT_SESSION_SECRET = "majordome-development-session-secret-key-32-chars-min"
_ALGORITHM = "HS256"


class TokenPurpose(StrEnum):
    SESSION = "session"
    OAUTH_STATE = "oauth_state"
    GIT_GATEWAY = "git_gateway"
    PREVIEW = "preview"
    SHARE = "share"


class WrongPurpose(jwt.InvalidTokenError):
    """A genuine token issued for something else."""


def get_session_secret() -> str:
    """Resolve session secret key from environment configuration."""
    secret = os.getenv("SESSION_SECRET") or os.getenv("NEXTAUTH_SECRET")
    if secret:
        return secret
    if os.getenv("ENVIRONMENT", "").strip().lower() == "production":
        raise RuntimeError("SESSION_SECRET is required in production")
    return DEFAULT_SESSION_SECRET


def sign(purpose: TokenPurpose, claims: dict[str, Any]) -> str:
    return jwt.encode({**claims, "typ": purpose.value}, get_session_secret(), algorithm=_ALGORITHM)


def read(purpose: TokenPurpose, token: str, *, verify_exp: bool = True) -> dict[str, Any]:
    """The claims of a genuine token issued for ``purpose``, else ``jwt.InvalidTokenError``."""
    claims: dict[str, Any] = jwt.decode(
        token,
        get_session_secret(),
        algorithms=[_ALGORITHM],
        options={"verify_exp": verify_exp, "require": ["exp"]},
    )
    if claims.get("typ") == purpose.value:
        return claims
    if purpose is TokenPurpose.SESSION and _is_session_from_before_purposes(claims):
        return claims
    raise WrongPurpose(f"Not a {purpose.value} token")


def _is_session_from_before_purposes(claims: dict[str, Any]) -> bool:
    """A sign-in from before sessions named their purpose (0.18 and older).

    Every other kind always named its own, so a genuine token with no ``typ`` can only be a
    session. The claims every session had are required as well. These sessions end on their own
    within 30 days, and nothing issues one any more.
    """
    return (
        "typ" not in claims
        and bool(claims.get("sub"))
        and claims.get("sub") == claims.get("user_id")
        and bool(claims.get("org_id"))
        and isinstance(claims.get("roles"), list)
    )
