"""Organization member administration (list members, change roles).

Admin/owner-only, scoped to the caller's organization. A role is the member's
``memberships`` row in this organization; a signed-in member's role is re-read within
15 seconds (``with_live_roles``), so a change applies without signing in again.
"""

from __future__ import annotations

import time
from typing import Any, Literal

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel, Field, model_validator
from sqlalchemy.ext.asyncio import AsyncSession

from api.auth.access import _require_admin as require_admin
from api.auth.local import LocalAccounts, SeveralOrganizations, generate_temporary_password
from api.auth.roles import ADMIN, OWNER, ROLES, assignable_role, invalidate_role
from api.auth.user_ids import random_user_id
from api.db.models import UserModel
from api.services.audit import AuditService
from api.services.identity_groups import GroupsUnknown, announce, follow_groups, provider_marks
from api.services.member_removal import (
    RemovalRefused,
    lock_members,
    remove_member,
    require_leadership_without,
    revoke_scim_tokens,
)
from api.services.memberships import Member, may_act_on, members, membership_row, set_by_hand
from api.services.provisioned_people import uses_groups

router = APIRouter(prefix="/v1", tags=["Admin · Users"])

# Roles a member may hold. `owner` and `admin` both carry administrative privileges.
# ``guest`` is internal (guest tokens, Slack guests), never a role an administrator assigns.
ALLOWED_USER_ROLES: tuple[str, ...] = ROLES
_ADMIN_ROLES = (OWNER, ADMIN)


class UserSummary(BaseModel):
    id: str
    email: str
    name: str
    role: str
    created_at: int
    follows_groups: bool = Field(
        default=False,
        description="Their role and teams come from their groups at the identity provider",
    )
    provisioned: bool = Field(
        default=False, description="The identity provider provisions and deactivates them (SCIM)"
    )


class UserPage(BaseModel):
    users: list[UserSummary]
    total: int


class UpdateUserRoleRequest(BaseModel):
    role: str | None = Field(
        default=None,
        description="One of owner | admin | member | viewer; set by hand, groups change it no more",
    )
    follows_groups: Literal[True] | None = Field(
        default=None, description="Let their groups at the identity provider decide from now on"
    )

    @model_validator(mode="after")
    def _one_change(self) -> UpdateUserRoleRequest:
        if (self.role is None) == (self.follows_groups is None):
            raise ValueError("Send either `role` or `follows_groups`.")
        return self


class UpdateUserRoleResponse(BaseModel):
    user: UserSummary
    note: str = "The new role applies to the member's open sessions within 15 seconds."


def _role_changed(user: UserSummary, scim_tokens: int) -> UpdateUserRoleResponse:
    changed = UpdateUserRoleResponse(user=user)
    if scim_tokens:
        changed.note += (
            " The provisioning tokens they had made as an owner stopped working: create another"
            " under Identity provider."
        )
    return changed


def _database(request: Request) -> Any:
    db_mgr = getattr(request.app.state, "db_manager", None)
    if db_mgr is None:
        raise HTTPException(status_code=503, detail="Database is not available")
    return db_mgr


def _require_admin(request: Request) -> tuple[str, str, list[str]]:
    return require_admin(request)


async def _require_may_act_on(
    session: AsyncSession, org_id: str, roles: list[str], *affected: str | None
) -> None:
    if not await may_act_on(session, org_id, roles, *affected):
        raise HTTPException(
            status_code=403, detail="Only an owner can add, change or reset an owner"
        )


def _to_summary(member: Member) -> UserSummary:
    return UserSummary(
        id=member.user_id,
        email=member.email,
        name=member.name,
        role=member.role,
        created_at=member.created_at,
    )


@router.get("/admin/users", response_model=UserPage)
async def list_org_users(
    request: Request,
    q: str | None = Query(default=None, description="Filter by email or name (substring)."),
    role: str | None = Query(default=None, description="Filter by exact role."),
    limit: int = Query(default=100, ge=1, le=500),
) -> UserPage:
    """List the organization's members (admin/owner only)."""
    org_id, _, _ = _require_admin(request)
    db_mgr = getattr(request.app.state, "db_manager", None)
    if db_mgr is None:
        raise HTTPException(status_code=503, detail="Database is not available")

    async with db_mgr.session(tenant_org_id=org_id) as session:
        found, total = await members(session, org_id, q=q, role=role, limit=limit)
        following, provisioned = await provider_marks(session, org_id)
    users = [
        _to_summary(m).model_copy(
            update={
                "follows_groups": m.user_id in following,
                "provisioned": m.user_id in provisioned,
            }
        )
        for m in found
    ]
    return UserPage(users=users, total=total)


async def _follow_groups(
    db_mgr: Any, org_id: str, user_id: str, admin_id: str, roles: list[str]
) -> UpdateUserRoleResponse:
    async with db_mgr.session(tenant_org_id=org_id) as session:
        await lock_members(session, org_id)
        membership = await membership_row(session, user_id, org_id)
        person = await session.get(UserModel, user_id)
        if membership is None or person is None:
            raise HTTPException(status_code=404, detail="User not found in this organization")
        await _require_may_act_on(session, org_id, roles, membership.role)
        if not await uses_groups(session, org_id):
            raise HTTPException(status_code=409, detail="Say first what a group gives.")
        may_make_owner = await may_act_on(session, org_id, roles, OWNER)
        try:
            changes = await follow_groups(session, org_id, user_id)
        except GroupsUnknown as err:
            raise HTTPException(
                status_code=409,
                detail="Their groups are not known yet: they must first sign in again through "
                "the identity provider.",
            ) from err
        if membership.role == OWNER and not may_make_owner:
            # Undoes all of it: an administrator makes no owner, by a group either.
            raise HTTPException(status_code=403, detail="Only an owner can make them an owner")
        summary = UserSummary(
            id=person.id,
            email=person.email,
            name=person.name,
            role=membership.role,
            created_at=membership.created_at,
            follows_groups=True,
        )
    await AuditService(db_mgr).record(
        "settings_change",
        org_id=org_id,
        actor_user_id=admin_id,
        result_summary=f"{summary.email} follows their identity provider groups",
        metadata={"target_user_id": user_id, "role": summary.role},
    )
    await announce(db_mgr, org_id, changes, admin_id)
    return _role_changed(summary, sum(change.scim_tokens for change in changes))


@router.patch("/admin/users/{user_id}", response_model=UpdateUserRoleResponse)
async def update_user_role(
    user_id: str,
    body: UpdateUserRoleRequest,
    request: Request,
) -> UpdateUserRoleResponse:
    """Change a member's role, or let their identity provider groups decide it and their teams
    (admin/owner only). Applies to their open sessions within 15 seconds.

    A role set here is set by hand: groups change neither it nor their teams any more.
    """
    org_id, admin_id, roles = _require_admin(request)
    if body.role is None:
        return await _follow_groups(_database(request), org_id, user_id, admin_id, roles)
    new_role = assignable_role(body.role) or ""
    if new_role not in ALLOWED_USER_ROLES:
        raise HTTPException(
            status_code=422,
            detail=f"Invalid role '{body.role}'. Allowed: {', '.join(ALLOWED_USER_ROLES)}.",
        )
    db_mgr = getattr(request.app.state, "db_manager", None)
    if db_mgr is None:
        raise HTTPException(status_code=503, detail="Database is not available")

    async with db_mgr.session(tenant_org_id=org_id) as session:
        await lock_members(session, org_id)
        membership = await membership_row(session, user_id, org_id)
        person = await session.get(UserModel, user_id)
        if membership is None or person is None:
            raise HTTPException(status_code=404, detail="User not found in this organization")
        await _require_may_act_on(session, org_id, roles, membership.role, new_role)

        # Never strand the organization without an owner (an administrator could then become one) or
        # administrator.
        if membership.role in _ADMIN_ROLES and membership.role != new_role:
            try:
                await require_leadership_without(
                    session, org_id, membership.role, still_admin=new_role in _ADMIN_ROLES
                )
            except RemovalRefused as err:
                raise HTTPException(status_code=err.status_code, detail=str(err)) from err

        membership.role = new_role
        ended = 0
        if new_role != OWNER:
            ended = await revoke_scim_tokens(session, org_id, user_id)
        await set_by_hand(session, user_id, org_id)
        if person.org_id == org_id:
            person.role = new_role
        await session.flush()
        invalidate_role(user_id)
        summary = UserSummary(
            id=person.id,
            email=person.email,
            name=person.name,
            role=new_role,
            created_at=membership.created_at,
        )

    await AuditService(db_mgr).record(
        "settings_change",
        org_id=org_id,
        actor_user_id=admin_id,
        result_summary=f"changed role of {summary.email} to '{new_role}'",
        metadata={"target_user_id": user_id, "role": new_role, "scim_tokens": ended},
    )
    return _role_changed(summary, ended)


class RemovedMember(BaseModel):
    id: str
    email: str
    role: str = Field(..., description="The role they held")
    revoked: dict[str, int] = Field(
        ..., description="How many keys, tokens and links of each kind were deleted"
    )
    runners: int = Field(..., description="How many runners were disconnected")
    guest_tokens: list[str] = Field(
        ..., description="Names of the guest API tokens they had made, which stopped working"
    )
    paused_missions: int
    stopped_sessions: int
    still_working: list[str] = Field(
        ..., description="What could not be stopped; send the request again to retry"
    )


@router.delete("/admin/users/{user_id}", response_model=RemovedMember)
async def remove_org_member(user_id: str, request: Request) -> RemovedMember:
    """Remove a member from the organization (admin/owner only; an owner, by an owner).

    Their sign-ins, API tokens, keys, connected accounts and runners stop working at once, their
    personal missions are paused and their work is stopped. Their sessions, agents and other
    objects are kept: see ``/v1/admin/former-members``. They come back only by an invitation.
    Refused (409) for yourself and for the last owner or administrator.
    """
    org_id, admin_id, roles = _require_admin(request)
    db_mgr = getattr(request.app.state, "db_manager", None)
    if db_mgr is None:
        raise HTTPException(status_code=503, detail="Database is not available")
    try:
        removal = await remove_member(request.app, org_id, user_id, by=admin_id, roles=roles)
    except RemovalRefused as err:
        raise HTTPException(status_code=err.status_code, detail=str(err)) from err
    await AuditService(db_mgr).record(
        "settings_change",
        org_id=org_id,
        actor_user_id=admin_id,
        result_summary=f"removed {removal.email} from the organization",
        metadata={
            "target_user_id": user_id,
            "role": removal.role,
            "revoked": removal.revoked,
            "runners": removal.runners,
            "guest_tokens": removal.guest_tokens,
            "paused_missions": removal.paused_missions,
        },
    )
    return RemovedMember(
        id=user_id,
        email=removal.email,
        role=removal.role,
        revoked=removal.revoked,
        runners=len(removal.runners),
        guest_tokens=removal.guest_tokens,
        paused_missions=len(removal.paused_missions),
        stopped_sessions=len(removal.stopped_sessions),
        still_working=removal.still_working,
    )


class CreateLocalUserRequest(BaseModel):
    email: str = Field(..., max_length=255)
    name: str = Field(..., min_length=1, max_length=255)
    role: str = Field(default="member")


class TemporaryCredential(BaseModel):
    user: UserSummary
    # Shown once, never stored in clear: hand it over out of band; the member must change it.
    temporary_password: str


def _local_accounts(request: Request) -> LocalAccounts:
    accounts = LocalAccounts(getattr(request.app.state, "db_manager", None))
    if not accounts.available:
        raise HTTPException(
            status_code=409,
            detail="Local accounts are not enabled (set LOCAL_AUTH_ENABLED=true; needs PostgreSQL).",
        )
    return accounts


@router.post("/admin/users", response_model=TemporaryCredential)
async def create_local_user(body: CreateLocalUserRequest, request: Request) -> TemporaryCredential:
    """Create a password-login member with a one-time temporary password (admin/owner only)."""
    org_id, admin_id, roles = _require_admin(request)
    accounts = _local_accounts(request)
    role = assignable_role(body.role) or ""
    if role not in ALLOWED_USER_ROLES:
        raise HTTPException(
            status_code=422, detail=f"Invalid role. Allowed: {', '.join(ALLOWED_USER_ROLES)}."
        )
    db_mgr = request.app.state.db_manager
    async with db_mgr.session(tenant_org_id=org_id) as session:
        await _require_may_act_on(session, org_id, roles, role)
    email = body.email.strip().lower()
    if "@" not in email or email.startswith("@") or email.endswith("@"):
        raise HTTPException(status_code=422, detail="Enter a valid e-mail address.")
    password = generate_temporary_password()
    user_id = random_user_id()
    try:
        await accounts.create_user(
            user_id=user_id,
            org_id=org_id,
            email=email,
            name=body.name.strip(),
            role=role,
            password=password,
            must_change=True,
        )
    except ValueError as err:
        raise HTTPException(status_code=409, detail=str(err)) from err
    await AuditService(db_mgr).record(
        "credential_change",
        org_id=org_id,
        actor_user_id=admin_id,
        result_summary=f"created local account {email}",
        metadata={"target_user_id": user_id, "role": role},
    )
    return TemporaryCredential(
        user=UserSummary(
            id=user_id, email=email, name=body.name.strip(), role=role, created_at=int(time.time())
        ),
        temporary_password=password,
    )


@router.post("/admin/users/{user_id}/reset-password", response_model=TemporaryCredential)
async def reset_local_password(user_id: str, request: Request) -> TemporaryCredential:
    """Issue a new one-time password for a member and unlock their account (admin/owner only).

    Refused (409) for a person who also belongs to another organization: one password opens them all.
    """
    org_id, admin_id, roles = _require_admin(request)
    accounts = _local_accounts(request)
    db_mgr = request.app.state.db_manager
    async with db_mgr.session(tenant_org_id=org_id) as session:
        target = await session.get(UserModel, user_id)
        membership = await membership_row(session, user_id, org_id)
        if target is None or membership is None:
            raise HTTPException(status_code=404, detail="User not found in this organization")
        await _require_may_act_on(session, org_id, roles, membership.role)
        summary = UserSummary(
            id=target.id,
            email=target.email,
            name=target.name,
            role=membership.role,
            created_at=membership.created_at,
        )
    password = generate_temporary_password()
    try:
        found = await accounts.reset_password(org_id, user_id, password)
    except SeveralOrganizations as err:
        raise HTTPException(status_code=409, detail=str(err)) from err
    if not found:
        raise HTTPException(status_code=404, detail="User not found in this organization")
    await AuditService(db_mgr).record(
        "credential_change",
        org_id=org_id,
        actor_user_id=admin_id,
        result_summary=f"reset the password of {summary.email}",
        metadata={"target_user_id": user_id},
    )
    return TemporaryCredential(user=summary, temporary_password=password)
