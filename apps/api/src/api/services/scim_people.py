"""People the identity provider provisions in one organization (SCIM Users).

What it says is kept in ``scim_users`` and never written to an account. Deactivating a person is
removing a member (``member_removal``), under the provider's name: activating them again gives
their access back, which it does not for someone an administrator removed.
"""

from __future__ import annotations

import time
import uuid
from collections import defaultdict
from collections.abc import Collection
from dataclasses import dataclass
from typing import Any

from fastapi import FastAPI
from sqlalchemy import ColumnElement, and_, delete, func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from api.auth.roles import ADMIN, MEMBER, OWNER, invalidate_role
from api.db.models import (
    FormerMemberModel,
    OrgInviteModel,
    ScimGroupMemberModel,
    ScimGroupModel,
    ScimUserModel,
    TeamMembershipModel,
    UserModel,
)
from api.services.audit import AuditService
from api.services.identity_groups import GroupChange, announce, apply_groups, identity_of
from api.services.member_removal import Removal, RemovalRefused, lock_members, remove_member
from api.services.memberships import belongs_to, role_in
from api.services.provisioned_people import SCIM_ACTOR, removed_by_hand, restore_member
from api.services.scim_protocol import ScimError, UserChanges, not_found, parse_filter

# An owner made the token, so what holds it removes as an owner does.
_AS_OWNER = [OWNER, ADMIN, MEMBER]
_REMOVED_BY_HAND = (
    "An administrator removed this person from the organization: only an invitation lets them back."
)


@dataclass(frozen=True)
class ScimPerson:
    id: str
    user_name: str
    external_id: str
    email: str
    display_name: str
    given_name: str
    family_name: str
    active: bool
    created_at: int
    updated_at: int
    # The groups they are in: ``(id, name)``.
    groups: list[tuple[str, str]]


def _in_force(org_id: str) -> ColumnElement[bool]:
    """Whether the person has access: active, and not removed by an administrator since."""
    removed = select(FormerMemberModel.user_id).where(
        FormerMemberModel.org_id == org_id, FormerMemberModel.removed_by != SCIM_ACTOR
    )
    return and_(
        ScimUserModel.active,
        or_(ScimUserModel.user_id.is_(None), ScimUserModel.user_id.not_in(removed)),
    )


def _matching(org_id: str, text: str) -> list[ColumnElement[bool]]:
    def same(column: Any, value: str) -> ColumnElement[bool]:
        return func.lower(column) == value.lower()

    found: list[ColumnElement[bool]] = []
    for name, value in parse_filter(text):
        if name == "username":
            found.append(same(ScimUserModel.user_name, value))
        elif name == "externalid":
            found.append(ScimUserModel.external_id == value)
        elif name == "id":
            found.append(ScimUserModel.id == value)
        elif name == "displayname":
            found.append(same(ScimUserModel.display_name, value))
        elif name == "active":
            found.append(_in_force(org_id).is_(value.lower() == "true"))
        elif name in ("emails", "emails.value", 'emails[type eq "work"].value'):
            found.append(same(ScimUserModel.email, value))
        else:
            raise ScimError(400, f"People cannot be filtered by `{name}`.", "invalidFilter")
    return found


async def _views(
    session: AsyncSession, org_id: str, rows: Collection[tuple[ScimUserModel, bool]]
) -> list[ScimPerson]:
    groups: dict[str, list[tuple[str, str]]] = defaultdict(list)
    held = await session.execute(
        select(ScimGroupMemberModel.scim_user_id, ScimGroupModel.id, ScimGroupModel.display_name)
        .join(ScimGroupModel, ScimGroupModel.id == ScimGroupMemberModel.group_id)
        .where(ScimGroupMemberModel.scim_user_id.in_([row.id for row, _ in rows]))
        .order_by(ScimGroupModel.display_name)
    )
    for person_id, group_id, name in held:
        groups[person_id].append((group_id, name))
    return [
        ScimPerson(
            id=row.id,
            user_name=row.user_name,
            external_id=row.external_id or "",
            email=row.email,
            display_name=row.display_name,
            given_name=row.given_name,
            family_name=row.family_name,
            active=active,
            created_at=row.created_at,
            updated_at=row.updated_at,
            groups=groups[row.id],
        )
        for row, active in rows
    ]


async def list_people(
    db_mgr: Any, org_id: str, *, matching: str | None, start: int, count: int
) -> tuple[list[ScimPerson], int]:
    conditions = [ScimUserModel.org_id == org_id]
    if matching:
        conditions += _matching(org_id, matching)
    async with db_mgr.session(tenant_org_id=org_id) as session:
        total = await session.scalar(
            select(func.count()).select_from(ScimUserModel).where(*conditions)
        )
        rows = await session.execute(
            select(ScimUserModel, _in_force(org_id))
            .where(*conditions)
            .order_by(ScimUserModel.created_at, ScimUserModel.id)
            .offset(start - 1)
            .limit(count)
        )
        return await _views(session, org_id, [(row, active) for row, active in rows]), total or 0


async def get_person(db_mgr: Any, org_id: str, person_id: str) -> ScimPerson:
    async with db_mgr.session(tenant_org_id=org_id) as session:
        rows = await session.execute(
            select(ScimUserModel, _in_force(org_id)).where(
                ScimUserModel.org_id == org_id, ScimUserModel.id == person_id
            )
        )
        found = await _views(session, org_id, [(row, active) for row, active in rows])
    if not found:
        raise not_found("User")
    return found[0]


async def _record(session: AsyncSession, org_id: str, person_id: str) -> ScimUserModel:
    record = await session.get(ScimUserModel, person_id, populate_existing=True)
    if record is None or record.org_id != org_id:
        raise not_found("User")
    return record


def _write(record: ScimUserModel, said: UserChanges) -> None:
    for name in ("user_name", "email", "display_name", "given_name", "family_name"):
        if (value := getattr(said, name)) is not None:
            setattr(record, name, value)
    if said.external_id is not None:
        record.external_id = said.external_id or None
    record.updated_at = int(time.time())


def _addresses(record: ScimUserModel) -> set[str]:
    return {a.lower() for a in (record.user_name, record.email) if "@" in a}


async def _accounts(
    session: AsyncSession, org_id: str, record: ScimUserModel, addresses: set[str]
) -> list[str]:
    """The members who are this person: their account, and any other with their address, since
    another way to sign in makes another account. Not one that another record stands for."""
    others = select(ScimUserModel.user_id).where(
        ScimUserModel.org_id == org_id,
        ScimUserModel.id != record.id,
        ScimUserModel.user_id.is_not(None),
    )
    same = and_(func.lower(UserModel.email).in_(addresses), UserModel.id.not_in(others))
    found = await session.scalars(
        select(UserModel.id)
        .where(belongs_to(org_id), or_(UserModel.id == record.user_id, same))
        .order_by(UserModel.created_at, UserModel.id)
    )
    return list(found)


def _taken() -> ScimError:
    return ScimError(409, "A user with this `userName` exists already.", "uniqueness")


async def _audit(db_mgr: Any, org_id: str, summary: str, metadata: dict[str, Any]) -> None:
    await AuditService(db_mgr).record(
        "settings_change",
        org_id=org_id,
        actor_user_id=SCIM_ACTOR,
        result_summary=f"identity provider: {summary}",
        metadata=metadata,
    )


async def create_person(app: FastAPI, org_id: str, said: UserChanges) -> ScimPerson:
    """Provision a person. A member with the address is the person, and keeps what they have; an
    account that is not a member's here is left alone until a sign-in proves the address."""
    db_mgr = app.state.db_manager
    now = int(time.time())
    record = ScimUserModel(id=uuid.uuid4().hex, org_id=org_id, active=True, created_at=now)
    _write(record, said)
    try:
        async with db_mgr.session(tenant_org_id=org_id) as session:
            await lock_members(session, org_id)
            named = select(ScimUserModel.id).where(
                ScimUserModel.org_id == org_id,
                func.lower(ScimUserModel.user_name) == record.user_name.lower(),
            )
            if await session.scalar(named) is not None:
                raise _taken()
            if said.active is not False:
                for address in _addresses(record):
                    if await removed_by_hand(session, org_id, None, address):
                        raise ScimError(409, _REMOVED_BY_HAND)
            accounts = await _accounts(session, org_id, record, _addresses(record))
            record.user_id = accounts[0] if accounts else None
            session.add(record)
    except IntegrityError as err:
        raise _taken() from err
    await _audit(
        db_mgr,
        org_id,
        f"provisioned {record.user_name}",
        {"scim_user_id": record.id, "target_user_id": record.user_id},
    )
    if said.active is False:
        await _deactivate(app, org_id, record.id, UserChanges())
    return await get_person(db_mgr, org_id, record.id)


async def change_person(app: FastAPI, org_id: str, person_id: str, said: UserChanges) -> ScimPerson:
    """Apply what a ``PUT`` or a ``PATCH`` says, activation and deactivation included."""
    db_mgr = app.state.db_manager
    try:
        if said.active is False:
            await _deactivate(app, org_id, person_id, said)
        else:
            await _update(db_mgr, org_id, person_id, said)
    except IntegrityError as err:
        raise _taken() from err
    return await get_person(db_mgr, org_id, person_id)


async def _update(db_mgr: Any, org_id: str, person_id: str, said: UserChanges) -> None:
    changes: list[GroupChange] = []
    restored = False
    async with db_mgr.session(tenant_org_id=org_id) as session:
        await lock_members(session, org_id)
        record = await _record(session, org_id, person_id)
        _write(record, said)
        if said.active:
            if record.user_id and await removed_by_hand(session, org_id, record.user_id):
                raise ScimError(409, _REMOVED_BY_HAND)
            restored = not record.active
            record.active = True
            if record.user_id and await role_in(session, record.user_id, org_id) is None:
                restored = True
                await restore_member(session, org_id, record.user_id)
                changes = await apply_groups(session, org_id, [record.user_id])
        name, user_id = record.user_name, record.user_id
    if restored:
        if user_id:
            invalidate_role(user_id)
        await _audit(
            db_mgr,
            org_id,
            f"activated {name} again",
            {"scim_user_id": person_id, "target_user_id": user_id},
        )
    await announce(db_mgr, org_id, changes, SCIM_ACTOR)


async def delete_person(app: FastAPI, org_id: str, person_id: str) -> None:
    """Deactivate the person and forget what was provisioned."""
    await _deactivate(app, org_id, person_id, UserChanges(), forget=True)


async def _keep_places(session: AsyncSession, org_id: str, user_id: str) -> None:
    """Remember the teams an administrator put them in, for the day they are active again."""
    rows = await session.execute(
        select(TeamMembershipModel.team_id, TeamMembershipModel.role).where(
            TeamMembershipModel.org_id == org_id,
            TeamMembershipModel.user_id == user_id,
            TeamMembershipModel.from_groups.is_(False),
        )
    )
    identity = await identity_of(session, org_id, user_id)
    identity.kept_teams = {team_id: role for team_id, role in rows}


async def _remove(app: FastAPI, org_id: str, person_id: str, user_id: str) -> Removal:
    async def mark(session: AsyncSession) -> None:
        # With the removal: a sign-in must never find them removed and still active.
        record = await _record(session, org_id, person_id)
        record.active = False
        record.user_id = record.user_id or user_id
        await _keep_places(session, org_id, user_id)

    try:
        return await remove_member(app, org_id, user_id, by=SCIM_ACTOR, roles=_AS_OWNER, first=mark)
    except RemovalRefused as err:
        raise ScimError(err.status_code, str(err)) from err


async def _deactivate(
    app: FastAPI, org_id: str, person_id: str, said: UserChanges, *, forget: bool = False
) -> None:
    """End the access of every account the person has here, then write what else was said.

    One account goes in each turn, and the last turn finds none, under the lock a sign-in takes:
    whoever came in meanwhile is seen, and nobody comes in after.
    """
    db_mgr = app.state.db_manager
    addresses: set[str] = set()
    while True:
        async with db_mgr.session(tenant_org_id=org_id) as session:
            await lock_members(session, org_id)
            record = await _record(session, org_id, person_id)
            addresses |= _addresses(record)
            accounts = await _accounts(session, org_id, record, addresses)
            if not accounts:
                was_active, name = record.active, record.user_name
                await _withdraw_invitations(session, org_id, addresses)
                if forget:
                    await session.delete(record)
                else:
                    _write(record, said)
                    record.active = False
                break
        removal = await _remove(app, org_id, person_id, accounts[0])
        await _audit(
            db_mgr,
            org_id,
            f"deactivated {removal.email}",
            {
                "scim_user_id": person_id,
                "target_user_id": removal.user_id,
                "role": removal.role,
                "revoked": removal.revoked,
                "runners": removal.runners,
                "guest_tokens": removal.guest_tokens,
                "paused_missions": removal.paused_missions,
                "still_working": removal.still_working,
            },
        )
    if forget or was_active:
        what = "deleted" if forget else "deactivated"
        await _audit(db_mgr, org_id, f"{what} {name}", {"scim_user_id": person_id})


async def _withdraw_invitations(session: AsyncSession, org_id: str, addresses: set[str]) -> None:
    await session.execute(
        delete(OrgInviteModel).where(
            OrgInviteModel.org_id == org_id,
            OrgInviteModel.accepted_at.is_(None),
            OrgInviteModel.email.in_(addresses),
        )
    )


@dataclass(frozen=True)
class Provisioning:
    active: int
    deactivated: int
    # Active, and never signed in yet.
    waiting: int


async def provisioning(db_mgr: Any, org_id: str) -> Provisioning:
    active = _in_force(org_id)
    async with db_mgr.session(tenant_org_id=org_id) as session:
        counts = await session.execute(
            select(
                func.count().filter(active),
                func.count().filter(~active),
                func.count().filter(active, ScimUserModel.user_id.is_(None)),
            ).where(ScimUserModel.org_id == org_id)
        )
        return Provisioning(*counts.one())
