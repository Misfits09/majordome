"""Groups the identity provider pushes (SCIM Groups): what they give is ``group_mappings``."""

from __future__ import annotations

import time
import uuid
from collections import defaultdict
from collections.abc import Callable, Collection
from dataclasses import dataclass
from typing import Any

from sqlalchemy import ColumnElement, String, any_, delete, func, literal, select
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from api.db.models import ScimGroupMemberModel, ScimGroupModel, ScimUserModel
from api.services.audit import AuditService
from api.services.identity_groups import GroupChange, announce, apply_groups
from api.services.member_removal import lock_members
from api.services.provisioned_people import SCIM_ACTOR
from api.services.scim_protocol import (
    GroupState,
    ScimError,
    group_patched,
    not_found,
    parse_filter,
)


@dataclass(frozen=True)
class ScimGroup:
    id: str
    display_name: str
    external_id: str
    created_at: int
    updated_at: int
    # ``(id, userName)`` of each; empty when the caller did not ask for them.
    members: list[tuple[str, str]]


def _any(ids: list[str]) -> Any:
    """One parameter however many ids there are: PostgreSQL takes 32,767 at most."""
    return any_(literal(ids, ARRAY(String)))


def _matching(text: str) -> list[ColumnElement[bool]]:
    found: list[ColumnElement[bool]] = []
    for name, value in parse_filter(text):
        if name == "displayname":
            found.append(func.lower(ScimGroupModel.display_name) == value.lower())
        elif name == "externalid":
            found.append(ScimGroupModel.external_id == value)
        elif name == "id":
            found.append(ScimGroupModel.id == value)
        elif name in ("members", "members.value"):
            holding = select(ScimGroupMemberModel.group_id).where(
                ScimGroupMemberModel.scim_user_id == value
            )
            found.append(ScimGroupModel.id.in_(holding))
        else:
            raise ScimError(400, f"Groups cannot be filtered by `{name}`.", "invalidFilter")
    return found


async def _views(
    session: AsyncSession, rows: Collection[ScimGroupModel], *, with_members: bool
) -> list[ScimGroup]:
    members: dict[str, list[tuple[str, str]]] = defaultdict(list)
    if with_members:
        held = await session.execute(
            select(ScimGroupMemberModel.group_id, ScimUserModel.id, ScimUserModel.user_name)
            .join(ScimUserModel, ScimUserModel.id == ScimGroupMemberModel.scim_user_id)
            .where(ScimGroupMemberModel.group_id.in_([row.id for row in rows]))
            .order_by(ScimUserModel.user_name)
        )
        for group_id, person_id, user_name in held:
            members[group_id].append((person_id, user_name))
    return [
        ScimGroup(
            id=row.id,
            display_name=row.display_name,
            external_id=row.external_id or "",
            created_at=row.created_at,
            updated_at=row.updated_at,
            members=members[row.id],
        )
        for row in rows
    ]


async def list_groups(
    db_mgr: Any, org_id: str, *, matching: str | None, start: int, count: int, with_members: bool
) -> tuple[list[ScimGroup], int]:
    conditions = [ScimGroupModel.org_id == org_id]
    if matching:
        conditions += _matching(matching)
    async with db_mgr.session(tenant_org_id=org_id) as session:
        total = await session.scalar(
            select(func.count()).select_from(ScimGroupModel).where(*conditions)
        )
        rows = await session.scalars(
            select(ScimGroupModel)
            .where(*conditions)
            .order_by(ScimGroupModel.created_at, ScimGroupModel.id)
            .offset(start - 1)
            .limit(count)
        )
        return await _views(session, list(rows), with_members=with_members), total or 0


async def _group(session: AsyncSession, org_id: str, group_id: str) -> ScimGroupModel:
    row = await session.get(ScimGroupModel, group_id)
    if row is None or row.org_id != org_id:
        raise not_found("Group")
    return row


async def get_group(
    db_mgr: Any, org_id: str, group_id: str, *, with_members: bool = True
) -> ScimGroup:
    async with db_mgr.session(tenant_org_id=org_id) as session:
        row = await _group(session, org_id, group_id)
        return (await _views(session, [row], with_members=with_members))[0]


async def _member_ids(session: AsyncSession, group_id: str) -> set[str]:
    held = select(ScimGroupMemberModel.scim_user_id).where(
        ScimGroupMemberModel.group_id == group_id
    )
    return set(await session.scalars(held))


async def _write(session: AsyncSession, row: ScimGroupModel, state: GroupState) -> list[str]:
    """Leave the group as ``state`` says; the accounts of who joined or left."""
    held = await _member_ids(session, row.id)
    joining, leaving = state.members - held, held - state.members
    known = set(
        await session.scalars(
            select(ScimUserModel.id).where(
                ScimUserModel.org_id == row.org_id,
                ScimUserModel.id == _any(sorted(joining)),
            )
        )
    )
    if joining - known:
        raise ScimError(400, "A member of the group is not a user here.", "invalidValue")
    row.display_name, row.external_id = state.display_name, state.external_id or None
    row.updated_at = int(time.time())
    await session.flush()
    await session.execute(
        delete(ScimGroupMemberModel).where(
            ScimGroupMemberModel.group_id == row.id,
            ScimGroupMemberModel.scim_user_id == _any(sorted(leaving)),
        )
    )
    session.add_all(
        ScimGroupMemberModel(group_id=row.id, scim_user_id=person_id, org_id=row.org_id)
        for person_id in joining
    )
    await session.flush()
    accounts = await session.scalars(
        select(ScimUserModel.user_id).where(
            ScimUserModel.id == _any(sorted(joining | leaving)),
            ScimUserModel.user_id.is_not(None),
        )
    )
    return [user_id for user_id in accounts if user_id]


def _taken() -> ScimError:
    return ScimError(409, "A group with this `displayName` exists already.", "uniqueness")


async def _report(
    db_mgr: Any, org_id: str, what: str, group_id: str, changes: list[GroupChange]
) -> None:
    await AuditService(db_mgr).record(
        "settings_change",
        org_id=org_id,
        actor_user_id=SCIM_ACTOR,
        result_summary=f"identity provider: {what}",
        metadata={"scim_group_id": group_id},
    )
    await announce(db_mgr, org_id, changes, SCIM_ACTOR)


async def create_group(db_mgr: Any, org_id: str, state: GroupState) -> ScimGroup:
    now = int(time.time())
    row = ScimGroupModel(
        id=uuid.uuid4().hex, org_id=org_id, display_name=state.display_name, created_at=now
    )
    try:
        async with db_mgr.session(tenant_org_id=org_id) as session:
            await lock_members(session, org_id)
            session.add(row)
            await _write(session, row, state)
            # Everybody: a sign-in may have named the group before it was pushed.
            changes = await apply_groups(session, org_id)
    except IntegrityError as err:
        raise _taken() from err
    await _report(db_mgr, org_id, f"created the group '{state.display_name}'", row.id, changes)
    return await get_group(db_mgr, org_id, row.id)


async def _change(
    db_mgr: Any, org_id: str, group_id: str, change: Callable[[GroupState], GroupState]
) -> ScimGroup:
    try:
        async with db_mgr.session(tenant_org_id=org_id) as session:
            await lock_members(session, org_id)
            row = await _group(session, org_id, group_id)
            before = (row.display_name, row.external_id or "")
            held = await _member_ids(session, group_id)
            state = change(GroupState(*before, members=held))
            moved = await _write(session, row, state)
            renamed = before != (state.display_name, state.external_id)
            changes = await apply_groups(session, org_id, None if renamed else moved)
    except IntegrityError as err:
        raise _taken() from err
    await _report(db_mgr, org_id, f"changed the group '{state.display_name}'", group_id, changes)
    return await get_group(db_mgr, org_id, group_id)


async def replace_group(db_mgr: Any, org_id: str, group_id: str, state: GroupState) -> ScimGroup:
    return await _change(db_mgr, org_id, group_id, lambda _: state)


async def patch_group(db_mgr: Any, org_id: str, group_id: str, body: object) -> ScimGroup:
    return await _change(db_mgr, org_id, group_id, lambda state: group_patched(state, body))


async def delete_group(db_mgr: Any, org_id: str, group_id: str) -> None:
    async with db_mgr.session(tenant_org_id=org_id) as session:
        await lock_members(session, org_id)
        row = await _group(session, org_id, group_id)
        name = row.display_name
        await session.delete(row)
        await session.flush()
        changes = await apply_groups(session, org_id)
    await _report(db_mgr, org_id, f"deleted the group '{name}'", group_id, changes)
