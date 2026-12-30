"""Opening an invitation without an account: whoever holds its link reads it, and chooses the name
and password of the address it names. The link is the credential; it works once."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel, Field

from api.auth.local import MAX_PASSWORD_LENGTH, AddressInUse, LocalAccounts, WeakPassword
from api.auth.roles import roles_for
from api.auth.session_manager import create_session_token, set_session_cookie
from api.routers.auth import throttle_password_attempts
from api.services.audit import AuditService
from api.services.memberships import InviteInvalid, read_invite

router = APIRouter(prefix="/api/auth/invitations", tags=["Authentication"])

MAX_TOKEN_LENGTH = 500


class InvitationRequest(BaseModel):
    token: str = Field(..., max_length=MAX_TOKEN_LENGTH)


class InvitationView(BaseModel):
    organization: str
    email: str
    role: str
    expires_at: int
    has_account: bool = Field(
        ..., description="The address has an account already: sign in with it to accept"
    )
    can_set_password: bool = Field(
        ..., description="Whether `accept` makes an account with a password for the address"
    )


class AcceptInvitationRequest(InvitationRequest):
    name: str = Field(..., min_length=1, max_length=255)
    password: str = Field(..., max_length=MAX_PASSWORD_LENGTH)


class InvitationAccepted(BaseModel):
    user_id: str
    org_id: str
    role: str


def _database(request: Request) -> Any:
    db_mgr = getattr(request.app.state, "db_manager", None)
    if db_mgr is None or getattr(db_mgr, "session_factory", None) is None:
        raise HTTPException(status_code=503, detail="Database is not available")
    return db_mgr


@router.post("/lookup", response_model=InvitationView)
async def look_up_invitation(body: InvitationRequest, request: Request) -> InvitationView:
    """What the invitation of a link is for; needs no sign-in. 410 when it was used, withdrawn or
    has expired."""
    db_mgr = _database(request)
    throttle_password_attempts(request)
    accounts = LocalAccounts(db_mgr)
    try:
        invite, organization = await read_invite(db_mgr, body.token)
    except InviteInvalid as err:
        raise HTTPException(status_code=410, detail=str(err)) from err
    has_account = await accounts.has_account(invite.email, invite.org_id)
    return InvitationView(
        organization=organization,
        email=invite.email,
        role=invite.role,
        expires_at=invite.expires_at,
        has_account=has_account,
        can_set_password=accounts.available and not has_account,
    )


@router.post("/accept", response_model=InvitationAccepted)
async def accept_invitation(
    body: AcceptInvitationRequest, request: Request, response: Response
) -> InvitationAccepted:
    """Accept an invitation by choosing a name and a password for its address, and sign in. Needs
    `LOCAL_AUTH_ENABLED`; refused (409) when the address has an account already, which its own
    sign-in opens."""
    db_mgr = _database(request)
    address = throttle_password_attempts(request)
    accounts = LocalAccounts(db_mgr)
    if not accounts.available:
        raise HTTPException(status_code=403, detail="Password sign-in is not enabled")
    name = body.name.strip()
    if not name:
        raise HTTPException(status_code=422, detail="Enter your name.")
    try:
        who = await accounts.join(body.token, name, body.password)
    except InviteInvalid as err:
        raise HTTPException(status_code=410, detail=str(err)) from err
    except AddressInUse as err:
        raise HTTPException(status_code=409, detail=str(err)) from err
    except WeakPassword as err:
        raise HTTPException(status_code=422, detail=str(err)) from err
    token = create_session_token(
        user_id=who.user_id,
        org_id=who.org_id,
        email=who.email,
        name=who.name,
        roles=roles_for(who.role),
        session_version=who.session_version,
        password_sign_in=True,
    )
    set_session_cookie(response, token)
    await AuditService(db_mgr).record(
        "login",
        org_id=who.org_id,
        actor_user_id=who.user_id,
        result_summary=f"accepted an invitation with a new password, as {who.role}",
        metadata={"address": address},
    )
    return InvitationAccepted(user_id=who.user_id, org_id=who.org_id, role=who.role)
