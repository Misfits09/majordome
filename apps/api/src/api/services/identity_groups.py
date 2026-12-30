"""What the groups of the identity provider give: a role in the organization, and teams.

An administrator says what each group gives (``group_mappings``). It applies to the people whose
membership follows their groups (``identity_members.by_groups``): those who join through the
provider once a group gives something, and those an administrator hands over. Everybody else was
put in their role and teams by hand, and keeps them.

Groups come from two places: those the last sign-in named, and those SCIM pushes. For a person
SCIM provisioned, a pushed group is known from SCIM alone, whose word is newer than a sign-in's.
"""

from __future__ import annotations

import logging
import uuid
from collections import defaultdict
from collections.abc import Collection, Iterable
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from api.auth.roles import ADMIN, MEMBER, OWNER, ROLES, invalidate_role
from api.auth.sign_in_admission import IdpIdentity, is_admin_email
from api.db.models import (
    GroupMappingModel,
    IdentityMemberModel,
    MembershipModel,
    ScimGroupMemberModel,
    ScimGroupModel,
    ScimUserModel,
    TeamMembershipModel,
    UserModel,
)
from api.services.audit import AuditService
from api.services.member_removal import (
    RemovalRefused,
    require_leadership_without,
    revoke_scim_tokens,
)

logger = logging.getLogger(__name__)

# Of one person, kept from their last sign-in; those that give something come first.
MAX_CLAIM_GROUPS = 500
MAX_GROUP_NAME = 255
# Past it, everybody is read instead of a list of names.
_NAMED_AT_MOST = 1000


@dataclass(frozen=True)
class GroupChange:
    """What following their groups changed for one person."""

    user_id: str
    email: str
    role_before: str
    role: str
    teams_joined: list[str] = field(default_factory=list)
    teams_left: list[str] = field(default_factory=list)
    # How many provisioning tokens of theirs were revoked: they are no owner any more.
    scim_tokens: int = 0


@dataclass(frozen=True)
class _Given:
    """What each group gives, by its name."""

    roles: dict[str, str]
    teams: dict[str, dict[str, str]]

    def role(self, groups: set[str]) -> str:
        held = {self.roles[group] for group in groups if group in self.roles}
        return next((role for role in ROLES if role in held), MEMBER)

    def places(self, groups: set[str]) -> dict[str, str]:
        """Each team and the role in it: its administrator, when any group says so."""
        places: dict[str, str] = {}
        for group in groups:
            for team_id, role in self.teams.get(group, {}).items():
                places[team_id] = ADMIN if ADMIN in (role, places.get(team_id)) else role
        return places


@dataclass(frozen=True)
class _Pushed:
    """What SCIM says: the names of every pushed group, and each linked person's groups."""

    names: set[str]
    of_person: dict[str, set[str]]


@dataclass
class _Person:
    membership: MembershipModel
    account: UserModel
    identity: IdentityMemberModel


async def _given(session: AsyncSession, org_id: str) -> _Given:
    roles: dict[str, str] = {}
    teams: dict[str, dict[str, str]] = defaultdict(dict)
    rows = await session.scalars(
        select(GroupMappingModel).where(GroupMappingModel.org_id == org_id)
    )
    for row in rows:
        if row.team_id is not None:
            teams[row.group_name][row.team_id] = row.team_role or MEMBER
        elif row.role is not None:
            roles[row.group_name] = row.role
    return _Given(roles, teams)


async def _pushed(session: AsyncSession, org_id: str, only: Collection[str] | None) -> _Pushed:
    groups: dict[str, set[str]] = {}
    rows = await session.execute(
        select(ScimGroupModel.id, ScimGroupModel.display_name, ScimGroupModel.external_id).where(
            ScimGroupModel.org_id == org_id
        )
    )
    # A group is mapped by its name, or by the id the provider gives it (Entra ID's claim).
    for group_id, name, external_id in rows:
        groups[group_id] = {name, external_id} if external_id else {name}
    linked = (
        select(ScimUserModel.user_id, ScimGroupMemberModel.group_id)
        .outerjoin(ScimGroupMemberModel, ScimGroupMemberModel.scim_user_id == ScimUserModel.id)
        .where(ScimUserModel.org_id == org_id, ScimUserModel.user_id.is_not(None))
    )
    if only is not None:
        linked = linked.where(ScimUserModel.user_id.in_(only))
    of_person: dict[str, set[str]] = defaultdict(set)
    for user_id, group_id in await session.execute(linked):
        if user_id is not None:
            of_person[user_id] |= groups.get(group_id, set())
    return _Pushed(set().union(*groups.values()), of_person)


async def _people(
    session: AsyncSession, org_id: str, only: Collection[str] | None
) -> list[_Person]:
    rows = (
        select(MembershipModel, UserModel, IdentityMemberModel)
        .join(UserModel, UserModel.id == MembershipModel.user_id)
        .join(
            IdentityMemberModel,
            (IdentityMemberModel.user_id == MembershipModel.user_id)
            & (IdentityMemberModel.org_id == MembershipModel.org_id),
        )
        .where(MembershipModel.org_id == org_id)
        .order_by(MembershipModel.created_at, MembershipModel.id)
    )
    if only is not None:
        rows = rows.where(MembershipModel.user_id.in_(only))
    return [_Person(*row) for row in await session.execute(rows)]


def _groups_of(person: _Person, pushed: _Pushed) -> set[str]:
    named = set(person.identity.claim_groups)
    if person.account.id not in pushed.of_person:
        return named
    if stale := named & pushed.names:
        # Forgotten for good: when SCIM drops the group, an old sign-in must not bring it back.
        person.identity.claim_groups = [g for g in person.identity.claim_groups if g not in stale]
    return (named - pushed.names) | pushed.of_person[person.account.id]


async def _lead_or_keep(session: AsyncSession, org_id: str, person: _Person, role: str) -> str:
    """``role``, or the one they hold when the organization would lose its last owner or
    administrator with it."""
    held = person.membership.role
    try:
        await require_leadership_without(session, org_id, held, still_admin=role in (OWNER, ADMIN))
    except RemovalRefused:
        logger.warning(
            "%s stays %s of %s: nobody else is, whatever their groups give",
            person.account.id,
            held,
            org_id,
        )
        return held
    return role


async def _apply_teams(
    session: AsyncSession, org_id: str, wanted: dict[str, dict[str, str]]
) -> tuple[dict[str, list[str]], dict[str, list[str]]]:
    """Give each person the places of their groups and take back those lost; who joined and who
    left which. A place set by hand is neither changed nor taken."""
    joined: dict[str, list[str]] = defaultdict(list)
    left: dict[str, list[str]] = defaultdict(list)
    rows = select(TeamMembershipModel).where(TeamMembershipModel.org_id == org_id)
    if len(wanted) <= _NAMED_AT_MOST:
        rows = rows.where(TeamMembershipModel.user_id.in_(wanted))
    missing = {user_id: dict(places) for user_id, places in wanted.items()}
    for row in await session.scalars(rows):
        if row.user_id not in wanted:
            continue
        role = missing[row.user_id].pop(row.team_id, None)
        if not row.from_groups:
            continue
        if role is None:
            left[row.user_id].append(row.team_id)
            await session.delete(row)
        elif row.role != role:
            row.role = role
    for user_id, places in missing.items():
        for team_id, role in places.items():
            joined[user_id].append(team_id)
            session.add(
                TeamMembershipModel(
                    id=f"tm_{uuid.uuid4().hex[:16]}",
                    org_id=org_id,
                    team_id=team_id,
                    user_id=user_id,
                    role=role,
                    from_groups=True,
                )
            )
    return joined, left


async def apply_groups(
    session: AsyncSession,
    org_id: str,
    only: Collection[str] | None = None,
    admins: Collection[str] = (),
) -> list[GroupChange]:
    """Give the people who follow their groups (``only`` these accounts) what the groups give.

    The operator's administrators (``ADMIN_EMAILS``) stay at least that; ``admins`` are those
    known as such by another address than their account's. The caller holds ``lock_members``, and
    reports the changes once committed (``announce``).
    """
    if only is not None and len(only) > _NAMED_AT_MOST:
        only = None
    given, pushed = await _given(session, org_id), await _pushed(session, org_id, only)
    people = await _people(session, org_id, only)
    # Read for everybody, so that nobody keeps a group SCIM took from them.
    groups = {person.account.id: _groups_of(person, pushed) for person in people}
    following = [person for person in people if person.identity.by_groups]
    wanted: dict[str, str] = {}
    for person in following:
        role = given.role(groups[person.account.id])
        named = person.account.id in admins or is_admin_email(person.account.email)
        if role not in (OWNER, ADMIN) and named:
            role = ADMIN
        wanted[person.account.id] = role
    before = {person.account.id: person.membership.role for person in following}
    ended: dict[str, int] = {}
    # Who gains comes first, so that one owner may take over from another.
    for person in sorted(following, key=lambda p: ROLES.index(wanted[p.account.id])):
        role, held = wanted[person.account.id], person.membership.role
        if role == held:
            continue
        if held in (OWNER, ADMIN):
            role = await _lead_or_keep(session, org_id, person, role)
        person.membership.role = role
        if role != OWNER:
            ended[person.account.id] = await revoke_scim_tokens(session, org_id, person.account.id)
        if person.account.org_id == org_id:
            person.account.role = role
        await session.flush()
    places = {p.account.id: given.places(groups[p.account.id]) for p in following}
    joined, left = await _apply_teams(session, org_id, places)
    await session.flush()
    return [
        GroupChange(
            user_id=person.account.id,
            email=person.account.email,
            role_before=before[person.account.id],
            role=person.membership.role,
            teams_joined=joined.get(person.account.id, []),
            teams_left=left.get(person.account.id, []),
            scim_tokens=ended.get(person.account.id, 0),
        )
        for person in following
        if before[person.account.id] != person.membership.role
        or person.account.id in joined
        or person.account.id in left
    ]


async def announce(db_mgr: Any, org_id: str, changes: Iterable[GroupChange], actor: str) -> None:
    """After the commit: the new roles are read at once here, and the changes are audited."""
    audit = AuditService(db_mgr)
    for change in changes:
        invalidate_role(change.user_id)
        moved = change.role != change.role_before
        what = f"role of {change.email} is now '{change.role}'" if moved else "teams changed"
        await audit.record(
            "settings_change" if moved else "team.member_changed",
            org_id=org_id,
            actor_user_id=actor,
            result_summary=f"identity provider groups: {what}",
            metadata={
                "target_user_id": change.user_id,
                "role": change.role,
                "teams_joined": change.teams_joined,
                "teams_left": change.teams_left,
                "scim_tokens": change.scim_tokens,
            },
        )


async def identity_of(session: AsyncSession, org_id: str, user_id: str) -> IdentityMemberModel:
    """What the provider says of the person here, begun when nothing was said yet."""
    identity = await session.get(IdentityMemberModel, (org_id, user_id))
    if identity is None:
        identity = IdentityMemberModel(
            org_id=org_id, user_id=user_id, by_groups=False, claim_groups=[], kept_teams={}
        )
        session.add(identity)
        await session.flush()
    return identity


class GroupsUnknown(Exception):
    """The provider never said which groups the person is in."""


async def _groups_known(session: AsyncSession, org_id: str, user_id: str) -> bool:
    if await session.get(IdentityMemberModel, (org_id, user_id)) is not None:
        return True
    pushed = await _pushed(session, org_id, [user_id])
    return bool(pushed.names) and user_id in pushed.of_person


async def follow_groups(session: AsyncSession, org_id: str, user_id: str) -> list[GroupChange]:
    """Let the groups decide the person's role and teams from now on. Refused while they are
    unknown, which is not "none": the person would lose what their groups are about to give."""
    if not await _groups_known(session, org_id, user_id):
        raise GroupsUnknown
    (await identity_of(session, org_id, user_id)).by_groups = True
    await session.flush()
    return await apply_groups(session, org_id, [user_id])


async def note_sign_in(
    session: AsyncSession, org_id: str, user_id: str, idp: IdpIdentity, *, admin: bool
) -> list[GroupChange]:
    """Keep the groups a sign-in names, for whoever they are, and apply them to who follows
    them. A sign-in that does not say leaves those of the last one."""
    given = await _given(session, org_id)
    mapped = given.roles.keys() | given.teams.keys()
    if idp.company and idp.groups is not None and mapped:
        named = [group for group in idp.groups if len(group) <= MAX_GROUP_NAME]
        named.sort(key=lambda group: group not in mapped)
        identity = await identity_of(session, org_id, user_id)
        identity.claim_groups = named[:MAX_CLAIM_GROUPS]
        await session.flush()
    return await apply_groups(session, org_id, [user_id], [user_id] if admin else ())


async def provider_marks(session: AsyncSession, org_id: str) -> tuple[set[str], set[str]]:
    """Whose role and teams follow their groups, and whom SCIM provisioned."""
    following = await session.scalars(
        select(IdentityMemberModel.user_id).where(
            IdentityMemberModel.org_id == org_id, IdentityMemberModel.by_groups
        )
    )
    provisioned = await session.scalars(
        select(ScimUserModel.user_id).where(
            ScimUserModel.org_id == org_id, ScimUserModel.user_id.is_not(None)
        )
    )
    return set(following), {user_id for user_id in provisioned if user_id}
