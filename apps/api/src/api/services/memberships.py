"""Who belongs to which organization, with which role, and the invitations that add people.

``users`` is a person's global identity; ``memberships`` (forced RLS) says which organizations
they belong to and their role in each. A person signs in to one organization at a time (the
session token's ``org_id``) and switches with ``POST /v1/auth/switch-org``.

A person's *home* organization (``users.org_id``) still counts as a membership with ``users.role``
when no membership row exists: chat and API token guests have only that. Someone an administrator
removed has neither (``former_members``) until they are invited again.
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
import time
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any

from sqlalchemy import and_, delete, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from api.auth.roles import ADMIN, OWNER, canonical_role
from api.db.models import (
    FormerMemberModel,
    IdentityMemberModel,
    MembershipModel,
    OrganizationModel,
    OrgInviteModel,
    TeamMembershipModel,
    UserModel,
)

INVITE_PREFIX = "rcinv_"
INVITE_LIFETIME_DAYS = 7
MAX_INVITE_LIFETIME_DAYS = 30
_ADMIN_ROLES = (OWNER, ADMIN)


@dataclass(frozen=True)
class Membership:
    org_id: str
    org_name: str
    role: str


@dataclass(frozen=True)
class Member:
    user_id: str
    email: str
    name: str
    role: str
    created_at: int


@dataclass(frozen=True)
class Invite:
    id: str
    org_id: str
    email: str
    role: str
    expires_at: int
    created_by: str
    created_at: int
    accepted_at: int | None


class AccessEnded(Exception):
    """An administrator removed the person from the organization."""

    def __init__(self) -> None:
        super().__init__(
            "Your access to this organization was ended. Ask an administrator for an invitation."
        )


class InviteInvalid(Exception):
    """The invitation does not exist, was used, expired, or names another e-mail address."""


def _has_database(db_mgr: Any) -> bool:
    return db_mgr is not None and getattr(db_mgr, "session_factory", None) is not None


async def role_in(session: AsyncSession, user_id: str, org_id: str) -> str | None:
    """The person's role in ``org_id``, or ``None`` when they are not a member."""
    row = (
        await session.execute(
            select(MembershipModel.role).where(
                MembershipModel.user_id == user_id, MembershipModel.org_id == org_id
            )
        )
    ).scalar_one_or_none()
    if row is not None:
        return canonical_role(row)
    user = await session.get(UserModel, user_id)
    if (
        user is not None
        and user.org_id == org_id
        and not await was_removed(session, user_id, org_id)
    ):
        return canonical_role(user.role)
    return None


async def was_removed(session: AsyncSession, user_id: str, org_id: str) -> bool:
    """Whether an administrator removed the person from ``org_id``, and nobody invited them since."""
    return await session.get(FormerMemberModel, (org_id, user_id)) is not None


async def address_was_removed(session: AsyncSession, email: str, org_id: str) -> bool:
    """Whether somebody with this address was removed from ``org_id``: another provider makes
    another account for the same person, which is no way back in."""
    former = (
        select(FormerMemberModel.user_id)
        .join(UserModel, UserModel.id == FormerMemberModel.user_id)
        .where(FormerMemberModel.org_id == org_id, func.lower(UserModel.email) == email.lower())
        .limit(1)
    )
    return (await session.execute(former)).scalar_one_or_none() is not None


async def require_access(db_mgr: Any, org_id: str, user_id: str) -> None:
    """Refuse (``AccessEnded``) to work for somebody who was removed: a wake, a queued message or
    a schedule outlives their sign-in."""
    if not _has_database(db_mgr):
        return
    async with db_mgr.session(tenant_org_id=org_id) as session:
        if await was_removed(session, user_id, org_id):
            raise AccessEnded


async def set_by_hand(session: AsyncSession, user_id: str, org_id: str) -> None:
    """An administrator decides the person's role and teams, no longer their groups."""
    person = (IdentityMemberModel.org_id == org_id, IdentityMemberModel.user_id == user_id)
    await session.execute(update(IdentityMemberModel).where(*person).values(by_groups=False))
    given = (TeamMembershipModel.org_id == org_id, TeamMembershipModel.user_id == user_id)
    await session.execute(update(TeamMembershipModel).where(*given).values(from_groups=False))


async def let_back_in(session: AsyncSession, user_id: str, org_id: str) -> None:
    """Forget that the person was removed from ``org_id``: an administrator invited them again."""
    await session.execute(
        delete(FormerMemberModel).where(
            FormerMemberModel.org_id == org_id, FormerMemberModel.user_id == user_id
        )
    )


def _at_home(org_id: str) -> Any:
    """A ``users`` condition: their home organization is ``org_id`` and they were not removed."""
    removed = select(FormerMemberModel.user_id).where(FormerMemberModel.org_id == org_id)
    return and_(UserModel.org_id == org_id, UserModel.id.not_in(removed))


def belongs_to(org_id: str) -> Any:
    """A ``users`` condition: the person is a member of ``org_id`` (a membership, or home)."""
    return or_(
        _at_home(org_id),
        UserModel.id.in_(select(MembershipModel.user_id).where(MembershipModel.org_id == org_id)),
    )


async def ensure_membership(
    session: AsyncSession, user_id: str, org_id: str, role: str
) -> MembershipModel:
    """The person's membership in ``org_id``, created with ``role`` when there is none."""
    existing = (
        await session.execute(
            select(MembershipModel).where(
                MembershipModel.user_id == user_id, MembershipModel.org_id == org_id
            )
        )
    ).scalar_one_or_none()
    if existing is not None:
        return existing
    membership = MembershipModel(
        id=f"mbr_{uuid.uuid4().hex[:16]}",
        user_id=user_id,
        org_id=org_id,
        role=canonical_role(role) if role != "guest" else "guest",
        created_at=int(time.time()),
    )
    session.add(membership)
    await session.flush()
    return membership


async def member_count(session: AsyncSession, org_id: str, *, exclude: tuple[str, ...]) -> int:
    """How many people belong to ``org_id`` (``exclude``: identities that are not people)."""
    return int(
        (
            await session.execute(
                select(func.count(MembershipModel.id)).where(
                    MembershipModel.org_id == org_id, MembershipModel.user_id.not_in(exclude)
                )
            )
        ).scalar_one()
    )


async def admin_count(
    session: AsyncSession, org_id: str, roles: tuple[str, ...] = _ADMIN_ROLES
) -> int:
    """How many people hold one of ``roles`` in ``org_id``."""
    return int(
        (
            await session.execute(
                select(func.count(MembershipModel.id)).where(
                    MembershipModel.org_id == org_id, MembershipModel.role.in_(roles)
                )
            )
        ).scalar_one()
    )


async def _has_owner(session: AsyncSession, org_id: str) -> bool:
    rows = select(MembershipModel.user_id).where(MembershipModel.org_id == org_id)
    owner = select(UserModel.id).where(
        or_(
            UserModel.id.in_(rows.where(MembershipModel.role == OWNER)),
            # A home organization still counts as a membership (see the module's docstring).
            and_(_at_home(org_id), UserModel.role == OWNER, UserModel.id.not_in(rows)),
        )
    )
    return (await session.execute(owner.limit(1))).scalar_one_or_none() is not None


async def may_act_on(
    session: AsyncSession, org_id: str, roles: list[str], *affected: str | None
) -> bool:
    """Whether a holder of ``roles`` may add, change or sign in for people of the ``affected`` roles.

    Only an owner may for an owner: an administrator who could do any of these would be one.
    While the organization has no owner (a new installation starts with an administrator), its
    administrators name the first.
    """
    if OWNER not in affected or OWNER in roles:
        return True
    return ADMIN in roles and not await _has_owner(session, org_id)


async def member_display_name(db_mgr: Any, org_id: str, user_id: str) -> str:
    """A member's name as people know it (their e-mail when they have none), or ""."""
    if db_mgr is None:
        return ""
    async with db_mgr.session(tenant_org_id=org_id) as session:
        user = await session.get(UserModel, user_id)
    return (user.name or user.email) if user is not None else ""


async def memberships_of(db_mgr: Any, user_id: str) -> list[Membership]:
    """Every organization the person belongs to (their own rows, across organizations)."""
    if not _has_database(db_mgr):
        return []
    async with db_mgr.session(tenant_user_id=user_id) as session:
        rows = (
            await session.execute(
                select(MembershipModel.org_id, MembershipModel.role)
                .where(MembershipModel.user_id == user_id)
                .order_by(MembershipModel.created_at)
            )
        ).all()
    memberships: list[Membership] = []
    for org_id, role in rows:
        async with db_mgr.session(tenant_org_id=org_id) as session:
            org = await session.get(OrganizationModel, org_id)
        memberships.append(Membership(org_id, org.name if org else org_id, canonical_role(role)))
    return memberships


async def still_belongs(db_mgr: Any, user_id: str, org_id: str) -> bool:
    """Whether the person is a member now. Without a database, memberships are not kept."""
    if not _has_database(db_mgr):
        return True
    async with db_mgr.session(tenant_org_id=org_id) as session:
        return await role_in(session, user_id, org_id) is not None


async def organization_to_enter(db_mgr: Any, user_id: str, home: str) -> str | None:
    """Where a person who signs in arrives: at home, else in the first organization they belong
    to; ``None`` when they belong to none."""
    async with db_mgr.session(tenant_org_id=home) as session:
        if await role_in(session, user_id, home) is not None:
            return home
    elsewhere = await memberships_of(db_mgr, user_id)
    return elsewhere[0].org_id if elsewhere else None


async def members(
    session: AsyncSession, org_id: str, *, q: str | None, role: str | None, limit: int
) -> tuple[list[Member], int]:
    """The organization's members (people with a membership row), filtered."""
    conditions: list[Any] = [MembershipModel.org_id == org_id]
    if q:
        like = f"%{q.strip()}%"
        conditions.append(UserModel.email.ilike(like) | UserModel.name.ilike(like))
    if role:
        conditions.append(MembershipModel.role == canonical_role(role))
    joined = select(UserModel, MembershipModel).join(
        MembershipModel, MembershipModel.user_id == UserModel.id
    )
    rows = (
        await session.execute(
            joined.where(*conditions)
            .order_by(MembershipModel.created_at.asc(), UserModel.id.asc())
            .limit(limit)
        )
    ).all()
    total = int(
        (
            await session.execute(
                select(func.count())
                .select_from(MembershipModel)
                .join(UserModel, MembershipModel.user_id == UserModel.id)
                .where(*conditions)
            )
        ).scalar_one()
    )
    return [
        Member(user.id, user.email, user.name, canonical_role(m.role), m.created_at)
        for user, m in rows
    ], total


async def membership_row(
    session: AsyncSession, user_id: str, org_id: str
) -> MembershipModel | None:
    return (
        await session.execute(
            select(MembershipModel).where(
                MembershipModel.user_id == user_id, MembershipModel.org_id == org_id
            )
        )
    ).scalar_one_or_none()


def _hash(secret: str) -> str:
    return hashlib.sha256(secret.encode()).hexdigest()


def _invite(row: OrgInviteModel) -> Invite:
    return Invite(
        row.id,
        row.org_id,
        row.email,
        row.role,
        row.expires_at,
        row.created_by,
        row.created_at,
        row.accepted_at,
    )


def parse_invite_token(token: str) -> tuple[str, str, str] | None:
    """``(org_id, invite_id, secret)`` from ``rcinv_<org>.<id>.<secret>``."""
    if not token.startswith(INVITE_PREFIX):
        return None
    parts = token[len(INVITE_PREFIX) :].split(".")
    if len(parts) != 3 or not all(parts):
        return None
    return parts[0], parts[1], parts[2]


async def create_invite(
    db_mgr: Any, org_id: str, email: str, role: str, created_by: str, lifetime_days: int
) -> tuple[Invite, str]:
    """A new invitation and its token (shown once; only its hash is stored)."""
    now = int(time.time())
    invite_id = secrets.token_hex(8)
    secret = secrets.token_urlsafe(24)
    row = OrgInviteModel(
        id=invite_id,
        org_id=org_id,
        email=email.strip().lower(),
        role=canonical_role(role),
        token_hash=_hash(secret),
        expires_at=now + lifetime_days * 86_400,
        created_by=created_by,
        created_at=now,
    )
    async with db_mgr.session(tenant_org_id=org_id) as session:
        session.add(row)
    return _invite(row), f"{INVITE_PREFIX}{org_id}.{invite_id}.{secret}"


async def list_invites(db_mgr: Any, org_id: str) -> list[Invite]:
    async with db_mgr.session(tenant_org_id=org_id) as session:
        rows = (
            await session.execute(
                select(OrgInviteModel)
                .where(OrgInviteModel.org_id == org_id)
                .order_by(OrgInviteModel.created_at.desc())
            )
        ).scalars()
        return [_invite(row) for row in rows]


async def revoke_invite(db_mgr: Any, org_id: str, invite_id: str) -> bool:
    async with db_mgr.session(tenant_org_id=org_id) as session:
        row = await session.get(OrgInviteModel, invite_id)
        if row is None or row.org_id != org_id:
            return False
        await session.delete(row)
        return True


async def open_invite(db_mgr: Any, org_id: str, email: str, token: str = "") -> Invite | None:
    """An unused, unexpired invitation for this address: the one ``token`` is the link of, else
    any in ``org_id``."""
    parsed = parse_invite_token(token)
    invite_org = parsed[0] if parsed else org_id
    conditions = [
        OrgInviteModel.org_id == invite_org,
        OrgInviteModel.email == email.strip().lower(),
        OrgInviteModel.accepted_at.is_(None),
        OrgInviteModel.expires_at > int(time.time()),
    ]
    if parsed:
        conditions += [
            OrgInviteModel.id == parsed[1],
            OrgInviteModel.token_hash == _hash(parsed[2]),
        ]
    async with db_mgr.session(tenant_org_id=invite_org) as session:
        row = (
            await session.execute(
                select(OrgInviteModel)
                .where(*conditions)
                .order_by(OrgInviteModel.created_at.desc())
                .limit(1)
            )
        ).scalar_one_or_none()
        return _invite(row) if row is not None else None


async def _usable_invite(session: AsyncSession, token: str, *, lock: bool) -> OrgInviteModel:
    parsed = parse_invite_token(token)
    if parsed is None:
        raise InviteInvalid("This invitation link is not valid.")
    org_id, invite_id, secret = parsed
    row = await session.get(OrgInviteModel, invite_id, with_for_update=lock or None)
    if (
        row is None
        or row.org_id != org_id
        or not hmac.compare_digest(row.token_hash, _hash(secret))
    ):
        raise InviteInvalid("This invitation link is not valid.")
    if row.accepted_at is not None:
        raise InviteInvalid("This invitation was already used.")
    if row.expires_at <= int(time.time()):
        raise InviteInvalid("This invitation has expired; ask for a new one.")
    return row


@asynccontextmanager
async def held_invite(
    db_mgr: Any, token: str
) -> AsyncIterator[tuple[AsyncSession, OrgInviteModel]]:
    """The invitation ``token`` is the link of, locked until the transaction it is given with
    ends: two people opening one link together would each find it unused."""
    parsed = parse_invite_token(token)
    if parsed is None:
        raise InviteInvalid("This invitation link is not valid.")
    async with db_mgr.session(tenant_org_id=parsed[0]) as session:
        yield session, await _usable_invite(session, token, lock=True)


async def read_invite(db_mgr: Any, token: str) -> tuple[Invite, str]:
    """The invitation ``token`` is the link of, and its organization's name."""
    parsed = parse_invite_token(token)
    if parsed is None:
        raise InviteInvalid("This invitation link is not valid.")
    async with db_mgr.session(tenant_org_id=parsed[0]) as session:
        row = await _usable_invite(session, token, lock=False)
        org = await session.get(OrganizationModel, row.org_id)
        return _invite(row), org.name if org else row.org_id


async def join_by_invite(session: AsyncSession, row: OrgInviteModel, user_id: str) -> str:
    """Use up the invitation (``held_invite``) for the person; the role they have now."""
    await let_back_in(session, user_id, row.org_id)
    if await membership_row(session, user_id, row.org_id) is None:
        await set_by_hand(session, user_id, row.org_id)
    membership = await ensure_membership(session, user_id, row.org_id, row.role)
    row.accepted_at, row.accepted_by = int(time.time()), user_id
    return canonical_role(membership.role)


async def accept_invite(db_mgr: Any, token: str, user_id: str, email: str) -> Membership:
    """Make the signed-in person a member of the invitation's organization.

    The invitation names an e-mail address; only the person signed in with it may use it, once.
    """
    async with held_invite(db_mgr, token) as (session, row):
        if row.email != email.strip().lower():
            raise InviteInvalid("This invitation is for another e-mail address.")
        role = await join_by_invite(session, row, user_id)
        org = await session.get(OrganizationModel, row.org_id)
        return Membership(row.org_id, org.name if org else row.org_id, role)
