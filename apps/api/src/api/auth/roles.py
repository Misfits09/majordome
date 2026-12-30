"""Role names and live role resolution for session-cookie identities.

A member holds one role in an organization: ``owner``, ``admin``, ``member`` or ``viewer``.
``guest`` is internal: guest API tokens and Slack guests, confined elsewhere. Older names are
read as their successors (``developer`` -> ``member``, ``readonly`` and a human ``guest`` ->
``viewer``), so a token minted before the rename keeps working with the same rights.

A signed session token carries the roles it was minted with and lives for days. Trusting
it alone means a demoted or removed admin keeps admin rights until the token expires, so
the database role is re-read (with a short cache) and overrides the token's claim. The same
read says whether the sign-in was ended since (``users.session_version``).
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass, replace
from typing import Any

from fastapi import HTTPException

from api.auth.context import RequestContext

logger = logging.getLogger(__name__)

ROLE_CACHE_TTL_SECONDS = 15.0


@dataclass(frozen=True)
class Standing:
    """What the database says about a person in one organization."""

    role: str | None
    session_version: int = 0
    must_change_password: bool = False


# (organization, person) -> (when it was read, what it said). An entry past its age is read again,
# and stands in while the database does not answer.
_cache: dict[tuple[str, str], tuple[float, Standing]] = {}

# Whose role is the membership's, not what their token says.
_MEMBER_SOURCES = frozenset({"session", "oidc"})

OWNER, ADMIN, MEMBER, VIEWER, GUEST = "owner", "admin", "member", "viewer", "guest"
ROLES: tuple[str, ...] = (OWNER, ADMIN, MEMBER, VIEWER)

_LEGACY_ROLES = {"developer": MEMBER, "readonly": VIEWER, "guest": VIEWER}

# What each stored role grants: higher roles include the ones below that can write.
_EXPANSION: dict[str, list[str]] = {
    OWNER: [OWNER, ADMIN, MEMBER],
    ADMIN: [ADMIN, MEMBER],
    MEMBER: [MEMBER],
    VIEWER: [VIEWER],
}


def canonical_role(role: str) -> str:
    """The current name of a stored or claimed role; an unknown one is held to ``viewer``."""
    name = (role or "").strip().lower()
    if name in _EXPANSION:
        return name
    return _LEGACY_ROLES.get(name, VIEWER)


def assignable_role(role: str) -> str | None:
    """A role a request may assign, under its current name (``developer`` and ``readonly`` are
    still accepted as ``member`` and ``viewer``); None for anything else."""
    name = (role or "").strip().lower()
    if name in _EXPANSION:
        return name
    return _LEGACY_ROLES.get(name) if name in ("developer", "readonly") else None


def roles_for(role: str) -> list[str]:
    """The roles a stored member role grants (``owner`` also acts as ``admin`` and ``member``)."""
    return list(_EXPANSION[canonical_role(role)])


def expand_roles(claimed: list[str]) -> list[str]:
    """Roles claimed by a token or header, expanded like a stored role (highest wins).

    A claimed ``guest`` is a viewer: only a guest API token, which never passes through here,
    keeps the ``guest`` role.
    """
    return roles_for(primary_role(claimed))


def primary_role(roles: list[str]) -> str:
    """The highest canonical role in ``roles``."""
    held = {canonical_role(role) for role in roles}
    return next((role for role in ROLES if role in held), VIEWER)


def is_admin(roles: list[str]) -> bool:
    return ADMIN in roles or OWNER in roles


def can_write(roles: list[str]) -> bool:
    """Whether the identity may change anything (a viewer only reads)."""
    return any(role in (OWNER, ADMIN, MEMBER, GUEST) for role in roles)


def require_writer(roles: list[str], action: str) -> None:
    """403 for a viewer; ``action`` completes "Viewers cannot ..."."""
    if not can_write(roles):
        raise HTTPException(status_code=403, detail=f"Forbidden: viewers cannot {action}")


def invalidate_role(user_id: str) -> None:
    for key in [key for key in _cache if key[1] == user_id]:
        _cache.pop(key, None)


def clear_role_cache() -> None:
    _cache.clear()


async def _read_standing(db_mgr: Any, user_id: str, org_id: str) -> Standing | None:
    from api.db.models import UserModel
    from api.services.memberships import role_in

    async with db_mgr.session(tenant_org_id=org_id) as session:
        user = await session.get(UserModel, user_id)
        if user is None:
            return None
        role = await role_in(session, user_id, org_id)
        return Standing(role, user.session_version, user.must_change_password)


async def _standing(
    db_mgr: Any, user_id: str, org_id: str, session_version: int
) -> Standing | None:
    """The person's standing, cached briefly; ``None`` when the installation has no such person."""
    key = (org_id, user_id)
    cached = _cache.get(key)
    # A token of a newer version than the one remembered was made after another replica raised it.
    if (
        cached is not None
        and cached[0] + ROLE_CACHE_TTL_SECONDS > time.monotonic()
        and session_version <= cached[1].session_version
    ):
        return cached[1]
    standing = await _read_standing(db_mgr, user_id, org_id)
    if standing is not None and standing.role is not None:
        # Never that someone is missing: signing in or an invitation lets them in, at once.
        _cache[key] = (time.monotonic(), standing)
    else:
        _cache.pop(key, None)
    return standing


def _last_known(ctx: RequestContext) -> Standing:
    """What stands while the database does not answer: the role last read here, else reading
    only. The token may say more than the person still holds."""
    cached = _cache.get((ctx.org_id, ctx.user_id))
    if cached is None:
        return Standing(VIEWER, ctx.session_version)
    known = cached[1]
    return replace(known, session_version=max(known.session_version, ctx.session_version))


async def with_live_roles(
    ctx: RequestContext, db_mgr: Any, *, changing_password: bool = False
) -> RequestContext | None:
    """Return ``ctx`` with the role the person holds now in the token's organization, or ``None``
    when the token opens nothing any more: they are not a member (removed since, or never), their
    sign-ins were ended after this one, or the installation has no such person.

    A person who signed in with a temporary password may only change it: ``None`` too, unless the
    caller handles ``must_change_password`` itself (``changing_password``).
    """
    if (
        ctx.source not in _MEMBER_SOURCES
        or db_mgr is None
        or getattr(db_mgr, "session_factory", None) is None
    ):
        return ctx
    try:
        standing = await _standing(db_mgr, ctx.user_id, ctx.org_id, ctx.session_version)
    except Exception as err:
        # A database blip must not lock everybody out.
        logger.warning("Live role lookup failed for %s: %s", ctx.user_id, err)
        standing = _last_known(ctx)
    if standing is None:
        from api.db.store import auto_provision_tenants_enabled

        # Development makes people as they are first seen; a bearer token never makes one.
        return ctx if auto_provision_tenants_enabled() and ctx.source == "session" else None
    if standing.role is None:
        logger.warning("Person %s is not a member of their token's %s", ctx.user_id, ctx.org_id)
        return None
    if ctx.source == "session" and ctx.session_version != standing.session_version:
        return None
    held = standing.must_change_password and ctx.password_sign_in is not False
    must_change = ctx.source == "session" and held
    if must_change and not changing_password:
        return None
    return replace(ctx, roles=roles_for(standing.role), must_change_password=must_change)
