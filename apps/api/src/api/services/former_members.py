"""What people who were removed from an organization left there: its administrators read it and
hand it to a member. Their personal memories are nobody else's, and stay unread."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from sqlalchemy import ColumnElement, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from api.auth.roles import can_write
from api.db.models import (
    AgentPersonaEntityModel,
    CustomSkillModel,
    ExternalSourceModel,
    FormerMemberModel,
    KnowledgeBaseModel,
    McpServerEntityModel,
    MissionModel,
    SessionModel,
    SessionTemplateModel,
    UserModel,
)
from api.services.memberships import role_in, was_removed
from specifications.interfaces.session import RESTRICTED_KEY

# How many sessions and objects of one person the detail names; the counts are of all of them.
MAX_LISTED = 200

_OWNED: dict[str, Any] = {
    "agents": AgentPersonaEntityModel,
    "skills": CustomSkillModel,
    "mcp_servers": McpServerEntityModel,
    "knowledge_bases": KnowledgeBaseModel,
    "missions": MissionModel,
    "templates": SessionTemplateModel,
    "external_sources": ExternalSourceModel,
}


class TransferRefused(Exception):
    """Why the objects cannot be handed over, with the HTTP status that says so."""

    def __init__(self, status_code: int, detail: str) -> None:
        super().__init__(detail)
        self.status_code = status_code


@dataclass(frozen=True)
class FormerMember:
    user_id: str
    email: str
    name: str
    role: str
    removed_by: str
    removed_at: int
    # How many sessions and objects of each kind they still own.
    owns: dict[str, int]


@dataclass(frozen=True)
class LeftObject:
    kind: str
    id: str
    name: str
    # An agent's instructions; empty for the other kinds.
    instructions: str = ""


def _sessions_of(org_id: str, user_id: Any) -> tuple[ColumnElement[bool], ...]:
    """Their sessions an administrator may open. A run that used its caller's own credentials is
    its readers' alone, and is not handed over."""
    return (
        SessionModel.org_id == org_id,
        SessionModel.user_id == user_id,
        SessionModel.metadata_json[RESTRICTED_KEY].as_string().is_(None),
    )


def _objects_of(model: Any, org_id: str, user_id: Any) -> tuple[Any, ...]:
    return (model.org_id == org_id, model.scope == "user", model.user_id == user_id)


async def former_members(db_mgr: Any, org_id: str) -> list[FormerMember]:
    """Everyone removed from the organization, the latest first, with what they still own."""
    who = FormerMemberModel.user_id
    counted = {"sessions": (SessionModel.id, _sessions_of(org_id, who))} | {
        kind: (model.id, _objects_of(model, org_id, who)) for kind, model in _OWNED.items()
    }
    counts = [
        select(func.count(column)).where(*conditions).correlate(FormerMemberModel).scalar_subquery()
        for column, conditions in counted.values()
    ]
    async with db_mgr.session(tenant_org_id=org_id) as session:
        rows = await session.execute(
            select(FormerMemberModel, UserModel, *counts)
            .join(UserModel, UserModel.id == who)
            .where(FormerMemberModel.org_id == org_id)
            .order_by(FormerMemberModel.removed_at.desc(), who)
        )
        return [
            FormerMember(
                user_id=person.id,
                email=person.email,
                name=person.name,
                role=former.role,
                removed_by=former.removed_by,
                removed_at=former.removed_at,
                owns=dict(zip(counted, (int(n) for n in owned), strict=True)),
            )
            for former, person, *owned in rows
        ]


async def left_by(db_mgr: Any, org_id: str, user_id: str) -> list[LeftObject] | None:
    """The sessions (latest first) and objects a former member left; ``None`` for anyone else,
    whose personal objects stay their own."""
    async with db_mgr.session(tenant_org_id=org_id) as session:
        if not await was_removed(session, user_id, org_id):
            return None
        sessions = await session.execute(
            select(SessionModel.id, SessionModel.title)
            .where(*_sessions_of(org_id, user_id))
            .order_by(SessionModel.updated_at.desc())
            .limit(MAX_LISTED)
        )
        left = [LeftObject("sessions", row_id, title) for row_id, title in sessions]
        for kind, model in _OWNED.items():
            rows = await session.scalars(
                select(model)
                .where(*_objects_of(model, org_id, user_id))
                .order_by(model.name, model.id)
                .limit(MAX_LISTED)
            )
            left += [
                LeftObject(kind, row.id, row.name, str(getattr(row, "system_prompt", "")))
                for row in rows
            ]
        return left


async def _free_skill_names(session: AsyncSession, org_id: str, old: str, new: str) -> None:
    """A person's skills have distinct names: rename those the new owner has one of already."""

    async def skills_of(user_id: str) -> list[CustomSkillModel]:
        owned = _objects_of(CustomSkillModel, org_id, user_id)
        return list(await session.scalars(select(CustomSkillModel).where(*owned)))

    held, moving = {skill.name for skill in await skills_of(new)}, await skills_of(old)
    taken = held | {skill.name for skill in moving}
    for skill in (s for s in moving if s.name in held):
        number = 2
        while (name := f"{skill.name[:58]}-{number}") in taken:
            number += 1
        skill.name = name
        taken.add(name)
    await session.flush()


async def transfer(db_mgr: Any, org_id: str, user_id: str, to_user_id: str) -> dict[str, int]:
    """Give a former member's sessions and objects to a member; how many of each. Missions stay
    paused: they would run with the new owner's permissions, who decides."""
    async with db_mgr.session(tenant_org_id=org_id) as session:
        # Held until the end, so that an invitation accepted meanwhile waits: what a member owns
        # is not an administrator's to give.
        former = await session.get(FormerMemberModel, (org_id, user_id), with_for_update=True)
        if former is None:
            raise TransferRefused(404, "Nobody who was removed has this id")
        role = await role_in(session, to_user_id, org_id)
        if role is None:
            raise TransferRefused(422, "The new owner is not a member of this organization")
        if not can_write([role]):
            raise TransferRefused(422, "A viewer cannot own sessions and agents")
        await _free_skill_names(session, org_id, user_id, to_user_id)
        moved: dict[str, int] = {}
        for kind, model, conditions in [
            ("sessions", SessionModel, _sessions_of(org_id, user_id)),
            *((k, m, _objects_of(m, org_id, user_id)) for k, m in _OWNED.items()),
        ]:
            rows = await session.execute(
                update(model).where(*conditions).values(user_id=to_user_id).returning(model.id)
            )
            moved[kind] = len(rows.all())
        return moved
