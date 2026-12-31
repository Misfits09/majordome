"""The tokens an identity provider provisions one organization with (SCIM).

Format: ``rcscim_<organization, base64url>.<token id>.<secret>``, for the reasons an API token has
(``auth/api_tokens``): the row is read under its organization's row-level security, and only a hash
of the 256-bit secret is stored. Such a token opens the SCIM routes and nothing else.
"""

from __future__ import annotations

import hmac
import secrets
import time
from dataclasses import dataclass
from typing import Any

from sqlalchemy import func, select

from api.auth.api_tokens import (
    LAST_USED_RESOLUTION_SECONDS,
    SCIM_TOKEN_PREFIX,
    TOKEN_PREFIX,
    format_token,
    hash_secret,
    parse_token,
)
from api.auth.roles import OWNER
from api.db.models import ScimTokenModel
from api.services.member_removal import lock_members
from api.services.memberships import AccessEnded, may_act_on, was_removed

# Two while a new one replaces the old, and some for a second provider.
MAX_SCIM_TOKENS = 5


class ScimTokenRefused(Exception):
    """Why no token is made, with the HTTP status that says so."""

    def __init__(self, status_code: int, detail: str) -> None:
        super().__init__(detail)
        self.status_code = status_code


@dataclass(frozen=True)
class ScimToken:
    id: str
    name: str
    created_by: str
    created_at: int
    last_used_at: int | None


def is_scim_token(raw: str) -> bool:
    return raw.startswith(SCIM_TOKEN_PREFIX)


def _stored(row: ScimTokenModel) -> ScimToken:
    return ScimToken(row.id, row.name, row.created_by, row.created_at, row.last_used_at)


async def create_scim_token(
    db_mgr: Any, org_id: str, name: str, *, by: str, roles: list[str]
) -> tuple[ScimToken, str]:
    """A new token and its record. It is shown now and never again."""
    token_id, secret = secrets.token_hex(8), secrets.token_urlsafe(32)
    async with db_mgr.session(tenant_org_id=org_id) as session:
        # A removal under way deletes their tokens: none is made after it.
        await lock_members(session, org_id)
        if await was_removed(session, by, org_id):
            raise ScimTokenRefused(403, str(AccessEnded()))
        # Who holds it removes anyone, an owner included.
        if not await may_act_on(session, org_id, roles, OWNER):
            raise ScimTokenRefused(403, "Only an owner can let an identity provider in.")
        held = await session.scalar(
            select(func.count()).select_from(ScimTokenModel).where(ScimTokenModel.org_id == org_id)
        )
        if (held or 0) >= MAX_SCIM_TOKENS:
            raise ScimTokenRefused(409, f"Revoke one first: at most {MAX_SCIM_TOKENS} are kept.")
        row = ScimTokenModel(
            id=token_id,
            org_id=org_id,
            name=name,
            secret_hash=hash_secret(secret),
            created_by=by,
            created_at=int(time.time()),
        )
        session.add(row)
    shared_form = format_token(org_id, token_id, secret)
    return _stored(row), SCIM_TOKEN_PREFIX + shared_form.removeprefix(TOKEN_PREFIX)


async def list_scim_tokens(db_mgr: Any, org_id: str) -> list[ScimToken]:
    async with db_mgr.session(tenant_org_id=org_id) as session:
        rows = await session.scalars(
            select(ScimTokenModel)
            .where(ScimTokenModel.org_id == org_id)
            .order_by(ScimTokenModel.created_at, ScimTokenModel.id)
        )
        return [_stored(row) for row in rows]


async def revoke_scim_token(db_mgr: Any, org_id: str, token_id: str) -> ScimToken | None:
    async with db_mgr.session(tenant_org_id=org_id) as session:
        row = await session.get(ScimTokenModel, token_id)
        if row is None or row.org_id != org_id:
            return None
        await session.delete(row)
        return _stored(row)


async def organization_of(db_mgr: Any, raw: str) -> str | None:
    """The organization the token provisions, or ``None`` if it is not valid."""
    if not is_scim_token(raw):
        return None
    parsed = parse_token(TOKEN_PREFIX + raw.removeprefix(SCIM_TOKEN_PREFIX))
    if parsed is None or "\x00" in parsed.org_id + parsed.token_id:
        return None
    now = int(time.time())
    async with db_mgr.session(tenant_org_id=parsed.org_id) as session:
        row = await session.get(ScimTokenModel, parsed.token_id)
        if (
            row is None
            or row.org_id != parsed.org_id
            or not hmac.compare_digest(row.secret_hash, hash_secret(parsed.secret))
        ):
            return None
        if row.last_used_at is None or now - row.last_used_at >= LAST_USED_RESOLUTION_SECONDS:
            row.last_used_at = now
        return parsed.org_id
