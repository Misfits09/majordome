"""People who were removed from the organization, and what they left (admin/owner only)."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field

from api.auth.access import _require_admin as require_admin
from api.services.audit import AuditService
from api.services.former_members import TransferRefused, former_members, left_by, transfer

router = APIRouter(prefix="/v1/admin/former-members", tags=["Admin · Users"])

_OWNS = "How many of each they still own: sessions, agents, skills, missions and other objects"


class FormerMemberSummary(BaseModel):
    id: str
    email: str
    name: str
    role: str = Field(..., description="The role they held")
    removed_by: str
    removed_at: int
    owns: dict[str, int] = Field(..., description=_OWNS)


class FormerMemberList(BaseModel):
    former_members: list[FormerMemberSummary]


class LeftObjectView(BaseModel):
    kind: str = Field(
        ...,
        description=(
            "sessions, agents, skills, mcp_servers, knowledge_bases, missions, templates or "
            "external_sources"
        ),
    )
    id: str
    name: str
    instructions: str = Field(default="", description="An agent's instructions")


class LeftObjects(BaseModel):
    objects: list[LeftObjectView] = Field(..., description="At most 200 of each kind")


class TransferRequest(BaseModel):
    to_user_id: str = Field(..., max_length=64, description="The member who gets everything")


class Transferred(BaseModel):
    moved: dict[str, int] = Field(..., description="How many of each kind changed hands")


def _admin(request: Request) -> tuple[str, str, Any]:
    org_id, admin_id, _ = require_admin(request)
    db_mgr = getattr(request.app.state, "db_manager", None)
    if db_mgr is None:
        raise HTTPException(status_code=503, detail="Database is not available")
    return org_id, admin_id, db_mgr


@router.get("", response_model=FormerMemberList)
async def list_former_members(request: Request) -> FormerMemberList:
    """The people removed from the organization, the latest first (admin/owner only)."""
    org_id, _, db_mgr = _admin(request)
    return FormerMemberList(
        former_members=[
            FormerMemberSummary(
                id=m.user_id,
                email=m.email,
                name=m.name,
                role=m.role,
                removed_by=m.removed_by,
                removed_at=m.removed_at,
                owns=m.owns,
            )
            for m in await former_members(db_mgr, org_id)
        ]
    )


@router.get("/{user_id}", response_model=LeftObjects)
async def get_left_objects(user_id: str, request: Request) -> LeftObjects:
    """What a removed person left, with their agents' instructions (admin/owner only). Any of the
    sessions opens like another one."""
    org_id, admin_id, db_mgr = _admin(request)
    left = await left_by(db_mgr, org_id, user_id)
    if left is None:
        raise HTTPException(status_code=404, detail="Nobody who was removed has this id")
    await AuditService(db_mgr).record(
        "settings_change",
        org_id=org_id,
        actor_user_id=admin_id,
        result_summary="read what a former member left",
        metadata={"target_user_id": user_id},
    )
    return LeftObjects(
        objects=[
            LeftObjectView(kind=o.kind, id=o.id, name=o.name, instructions=o.instructions)
            for o in left
        ]
    )


@router.post("/{user_id}/transfer", response_model=Transferred)
async def transfer_left_objects(
    user_id: str, body: TransferRequest, request: Request
) -> Transferred:
    """Give a removed person's sessions and objects to a member (admin/owner only). Their missions
    stay paused, their keys were deleted and their personal memories go to nobody."""
    org_id, admin_id, db_mgr = _admin(request)
    try:
        moved = await transfer(db_mgr, org_id, user_id, body.to_user_id)
    except TransferRefused as err:
        raise HTTPException(status_code=err.status_code, detail=str(err)) from err
    await AuditService(db_mgr).record(
        "ownership.moved",
        org_id=org_id,
        actor_user_id=admin_id,
        result_summary="gave a former member's sessions and objects to a member",
        metadata={"from_user_id": user_id, "to_user_id": body.to_user_id, "moved": moved},
    )
    return Transferred(moved=moved)
