"""Signed, expiring OAuth state and flow secrets.

The ``state`` URL parameter travels through the provider and the user's address bar, so it is
signed (a forged ``link_only``/``user_id`` is rejected) but must never carry secrets. The PKCE
verifier and nonce live in a second signed token held in an HttpOnly cookie that only this
browser sends back, bound to the state it belongs to.
"""

from __future__ import annotations

import time
from typing import Any

import jwt

from . import signed_token
from .signed_token import TokenPurpose

STATE_TTL_SECONDS = 600


def sign(payload: dict[str, Any]) -> str:
    now = int(time.time())
    return signed_token.sign(
        TokenPurpose.OAUTH_STATE, {**payload, "iat": now, "exp": now + STATE_TTL_SECONDS}
    )


def signed_purpose(token: str) -> str | None:
    """The ``purpose`` of a genuine state token even once expired, else ``None``.

    Tells which flow a returning browser belongs to, so an expired link is reported as
    expired by its own flow instead of being mistaken for another one.
    """
    try:
        claims = signed_token.read(TokenPurpose.OAUTH_STATE, token, verify_exp=False)
    except jwt.InvalidTokenError:
        return None
    return str(claims.get("purpose"))


def verify(token: str) -> dict[str, Any]:
    """The payload of a genuine, unexpired state token, or ``ValueError``."""
    try:
        return signed_token.read(TokenPurpose.OAUTH_STATE, token)
    except jwt.InvalidTokenError as err:
        raise ValueError("Invalid or expired OAuth state") from err
