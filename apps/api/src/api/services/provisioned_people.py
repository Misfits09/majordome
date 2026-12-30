"""Where a sign-in meets what the identity provider provisioned (SCIM).

A provisioned person is a record of one organization, not an account: the provider only says an
address, which proves nothing. The record finds its account when a sign-in proves the address, as
an invitation does, or at once when the address is already a member's.
"""

from __future__ import annotations

import uuid

from sqlalchemy import func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from api.db.models import (
    FormerMemberModel,
    GroupMappingModel,
    IdentityMemberModel,
    MembershipModel,
    ScimUserModel,
    TeamMembershipModel,
    TeamModel,
    UserModel,
)
from api.services.memberships import ensure_membership, let_back_in

# Who removed a person whom the identity provider deactivated: only then does it let them back.
SCIM_ACTOR = "scim"


async def uses_groups(session: AsyncSession, org_id: str) -> bool:
    """Whether an administrator said what any group gives."""
    found = select(GroupMappingModel.id).where(GroupMappingModel.org_id == org_id).limit(1)
    return await session.scalar(found) is not None


async def uses_provider(session: AsyncSession, org_id: str) -> bool:
    """Whether the organization set up groups or provisioning at all."""
    provisioned = select(ScimUserModel.id).where(ScimUserModel.org_id == org_id).limit(1)
    return await uses_groups(session, org_id) or await session.scalar(provisioned) is not None


async def record_of(
    session: AsyncSession, org_id: str, user_id: str | None, address: str = ""
) -> ScimUserModel | None:
    """What was provisioned for the account, else for ``address``, which the caller has proved.
    An active record comes first: a leaver's address may be a newcomer's now, and a person who
    came back may have a new record beside the old one."""
    record: ScimUserModel | None = None
    if user_id:
        linked = select(ScimUserModel).where(
            ScimUserModel.org_id == org_id, ScimUserModel.user_id == user_id
        )
        record = await session.scalar(linked.order_by(ScimUserModel.active.desc()).limit(1))
    if not address or (record is not None and record.active):
        return record
    wanted = address.strip().lower()
    named = select(ScimUserModel).where(
        ScimUserModel.org_id == org_id,
        or_(
            func.lower(ScimUserModel.user_name) == wanted,
            func.lower(ScimUserModel.email) == wanted,
        ),
    )
    ordered = named.order_by(ScimUserModel.active.desc(), ScimUserModel.created_at)
    if record is not None:
        # Not a record that stands for somebody else, who has their address now.
        ordered = ordered.where(ScimUserModel.active, ScimUserModel.user_id.is_(None))
    found: ScimUserModel | None = await session.scalar(ordered.limit(1))
    return found or record


async def link_record(session: AsyncSession, record: ScimUserModel, user_id: str) -> None:
    """The record stands for the account from now on, and no older one does: deleting that one
    must not remove the person."""
    await session.execute(
        update(ScimUserModel)
        .where(ScimUserModel.org_id == record.org_id, ScimUserModel.user_id == user_id)
        .values(user_id=None)
    )
    record.user_id = user_id


async def removed_by_hand(
    session: AsyncSession, org_id: str, user_id: str | None, address: str = ""
) -> bool:
    """Whether an administrator, not the provider, removed the person or somebody with their
    address: provisioning does not undo that, an invitation does."""
    who = [FormerMemberModel.user_id == user_id] if user_id else []
    if address:
        who.append(func.lower(UserModel.email) == address.strip().lower())
    removed = (
        select(FormerMemberModel.user_id)
        .join(UserModel, UserModel.id == FormerMemberModel.user_id)
        .where(
            FormerMemberModel.org_id == org_id,
            FormerMemberModel.removed_by != SCIM_ACTOR,
            or_(*who),
        )
        .limit(1)
    )
    return bool(who) and await session.scalar(removed) is not None


async def restore_member(session: AsyncSession, org_id: str, user_id: str) -> MembershipModel:
    """Undo a deactivation: the role they held and the teams they were put in by hand. What was
    revoked (tokens, keys, linked accounts) stays revoked, and their missions stay paused."""
    former = await session.get(FormerMemberModel, (org_id, user_id))
    role = former.role if former is not None else "member"
    await let_back_in(session, user_id, org_id)
    membership = await ensure_membership(session, user_id, org_id, role)
    identity = await session.get(IdentityMemberModel, (org_id, user_id))
    if identity is not None and identity.kept_teams:
        existing = await session.scalars(
            select(TeamModel.id).where(
                TeamModel.org_id == org_id, TeamModel.id.in_(identity.kept_teams)
            )
        )
        for team_id in existing:
            session.add(
                TeamMembershipModel(
                    id=f"tm_{uuid.uuid4().hex[:16]}",
                    org_id=org_id,
                    team_id=team_id,
                    user_id=user_id,
                    role=identity.kept_teams[team_id],
                )
            )
        identity.kept_teams = {}
    await session.flush()
    return membership
