"""What an administrator says each group of the identity provider gives (``identity_groups``)."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from api.db.models import (
    GroupMappingModel,
    IdentityMemberModel,
    ScimGroupModel,
    TeamModel,
)
from api.services.identity_groups import GroupChange, apply_groups
from api.services.member_removal import lock_members
from api.services.memberships import may_act_on

MAX_MAPPINGS = 500
# How many group names the page suggests.
MAX_SUGGESTED = 200


class MappingRefused(Exception):
    """Why a group cannot give this, with the HTTP status that says so."""

    def __init__(self, status_code: int, detail: str) -> None:
        super().__init__(detail)
        self.status_code = status_code


@dataclass(frozen=True)
class GroupMapping:
    id: str
    group: str
    role: str | None
    team_id: str | None
    team_name: str | None
    team_role: str | None


async def _require_owner_for(
    session: AsyncSession, org_id: str, roles: list[str], *affected: str | None
) -> None:
    if not await may_act_on(session, org_id, roles, *affected):
        raise MappingRefused(403, "Only an owner can change which group makes an owner.")


async def list_mappings(db_mgr: Any, org_id: str) -> list[GroupMapping]:
    async with db_mgr.session(tenant_org_id=org_id) as session:
        rows = await session.execute(
            select(GroupMappingModel, TeamModel.name)
            .outerjoin(TeamModel, TeamModel.id == GroupMappingModel.team_id)
            .where(GroupMappingModel.org_id == org_id)
            .order_by(func.lower(GroupMappingModel.group_name), GroupMappingModel.created_at)
        )
        return [
            GroupMapping(m.id, m.group_name, m.role, m.team_id, team_name, m.team_role)
            for m, team_name in rows
        ]


async def groups_seen(db_mgr: Any, org_id: str) -> list[str]:
    """Names of groups the provider sent: pushed by SCIM, or named by a member's sign-in."""
    async with db_mgr.session(tenant_org_id=org_id) as session:
        pushed = await session.scalars(
            select(ScimGroupModel.display_name)
            .where(ScimGroupModel.org_id == org_id)
            .order_by(func.lower(ScimGroupModel.display_name))
            .limit(MAX_SUGGESTED)
        )
        named = (
            select(func.jsonb_array_elements_text(IdentityMemberModel.claim_groups).label("name"))
            .where(IdentityMemberModel.org_id == org_id)
            .subquery()
        )
        claimed = await session.scalars(
            select(named.c.name).distinct().order_by(named.c.name).limit(MAX_SUGGESTED)
        )
        found = list(dict.fromkeys([*pushed, *claimed]))
    return found[:MAX_SUGGESTED]


async def _existing(
    session: AsyncSession, org_id: str, group: str, team_id: str | None
) -> GroupMappingModel | None:
    target = (
        GroupMappingModel.role.is_not(None)
        if team_id is None
        else GroupMappingModel.team_id == team_id
    )
    row: GroupMappingModel | None = await session.scalar(
        select(GroupMappingModel).where(
            GroupMappingModel.org_id == org_id, GroupMappingModel.group_name == group, target
        )
    )
    return row


async def set_mapping(
    db_mgr: Any,
    org_id: str,
    *,
    group: str,
    role: str | None,
    team_id: str | None,
    team_role: str | None,
    by: str,
    roles: list[str],
) -> tuple[str, list[GroupChange]]:
    """Say what ``group`` gives: its role in the organization, or its place in one team, instead
    of what it gave there before. The mapping's id, and what that changed for people."""
    async with db_mgr.session(tenant_org_id=org_id) as session:
        await lock_members(session, org_id)
        row = await _existing(session, org_id, group, team_id)
        await _require_owner_for(session, org_id, roles, role, row.role if row else None)
        if team_id is not None:
            team = await session.get(TeamModel, team_id)
            if team is None or team.org_id != org_id:
                raise MappingRefused(404, "Team not found.")
        if row is None:
            held = await session.scalar(
                select(func.count())
                .select_from(GroupMappingModel)
                .where(GroupMappingModel.org_id == org_id)
            )
            if (held or 0) >= MAX_MAPPINGS:
                raise MappingRefused(409, f"At most {MAX_MAPPINGS} mappings can be kept.")
            row = GroupMappingModel(
                id=f"gmap_{uuid.uuid4().hex[:16]}",
                org_id=org_id,
                group_name=group,
                team_id=team_id,
                created_by=by,
            )
            session.add(row)
        row.role, row.team_role = role, team_role
        await session.flush()
        return row.id, await apply_groups(session, org_id)


async def delete_mapping(
    db_mgr: Any, org_id: str, mapping_id: str, *, roles: list[str]
) -> tuple[str, list[GroupChange]]:
    """The group gives this no more; its name, and what that changed for people."""
    async with db_mgr.session(tenant_org_id=org_id) as session:
        await lock_members(session, org_id)
        row = await session.get(GroupMappingModel, mapping_id)
        if row is None or row.org_id != org_id:
            raise MappingRefused(404, "Mapping not found.")
        await _require_owner_for(session, org_id, roles, row.role)
        await session.delete(row)
        await session.flush()
        return row.group_name, await apply_groups(session, org_id)
