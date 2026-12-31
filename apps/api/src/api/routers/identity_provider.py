"""Set-up of the identity provider: what its groups give, and the tokens it provisions people
with (admin/owner only)."""

from __future__ import annotations

from typing import Any, Literal

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field, model_validator

from api.auth.access import _require_admin as require_admin
from api.auth.oidc import OidcConfig, groups_claim
from api.auth.origin import public_origin
from api.auth.roles import OWNER
from api.services.audit import AuditService
from api.services.group_mappings import (
    GroupMapping,
    MappingRefused,
    delete_mapping,
    groups_seen,
    list_mappings,
    set_mapping,
)
from api.services.identity_groups import MAX_GROUP_NAME, announce
from api.services.memberships import may_act_on
from api.services.scim_people import provisioning
from api.services.scim_tokens import (
    ScimToken,
    ScimTokenRefused,
    create_scim_token,
    list_scim_tokens,
    revoke_scim_token,
)

router = APIRouter(prefix="/v1/admin/identity-provider", tags=["Admin · Users"])


class GroupMappingView(BaseModel):
    id: str
    group: str
    role: str | None = Field(default=None, description="The role it gives in the organization")
    team_id: str | None = Field(default=None, description="Or the team it puts people in")
    team_name: str | None = None
    team_role: str | None = None


class ScimTokenView(BaseModel):
    id: str = Field(..., description="Token id (the secret is never shown again)")
    name: str
    created_by: str
    created_at: int = Field(..., description="Unix seconds")
    last_used_at: int | None = Field(
        default=None, description="Unix seconds, to the minute; null if never used"
    )


class CreateScimTokenRequest(BaseModel):
    name: str = Field(..., min_length=1, max_length=100, description="Such as the provider's name")


class CreatedScimToken(ScimTokenView):
    token: str = Field(..., description="What the provider sends as a bearer token; shown once")


class RevokedScimToken(BaseModel):
    revoked: bool


class ProvisionedCount(BaseModel):
    active: int
    deactivated: int
    waiting: int = Field(..., description="Active, and never signed in yet")


class IdentityProviderView(BaseModel):
    acts_as_owner: bool = Field(
        ...,
        description="Whether the caller may map the owner role and create tokens: an owner, or an "
        "administrator while the organization has no owner",
    )
    openid_connect: bool = Field(..., description="Whether people sign in through OpenID Connect")
    groups_claim: str = Field(..., description="The claim groups are read from at each sign-in")
    mappings: list[GroupMappingView]
    groups_seen: list[str] = Field(
        ..., description="Names the provider sent, as suggestions (at most 200)"
    )
    scim_url: str = Field(..., description="The base URL to give the provider")
    scim_tokens: list[ScimTokenView]
    provisioned: ProvisionedCount


class GroupMappingBody(BaseModel):
    group: str = Field(
        ..., max_length=MAX_GROUP_NAME, description="The group, exactly as the provider names it"
    )
    role: Literal["owner", "admin", "member", "viewer"] | None = None
    team_id: str | None = Field(default=None, max_length=64)
    team_role: Literal["admin", "member"] | None = None

    @model_validator(mode="after")
    def _one_target(self) -> GroupMappingBody:
        self.group = self.group.strip()
        if not self.group or "\x00" in self.group:
            raise ValueError("Name a group.")
        if (self.role is None) == (self.team_id is None):
            raise ValueError("A mapping gives either a role or a place in a team.")
        if self.team_id is None:
            self.team_role = None
        elif self.team_role is None:
            self.team_role = "member"
        return self


class GroupMappingSaved(BaseModel):
    id: str
    changed: int = Field(..., description="How many people's role or teams changed at once")


class GroupMappingDeleted(BaseModel):
    changed: int = Field(..., description="How many people's role or teams changed at once")


def _admin(request: Request) -> tuple[str, str, list[str], Any]:
    org_id, admin_id, roles = require_admin(request)
    db_mgr = getattr(request.app.state, "db_manager", None)
    if db_mgr is None or getattr(db_mgr, "session_factory", None) is None:
        raise HTTPException(status_code=503, detail="Database is not available")
    return org_id, admin_id, roles, db_mgr


def _mapping(mapping: GroupMapping) -> GroupMappingView:
    return GroupMappingView(
        id=mapping.id,
        group=mapping.group,
        role=mapping.role,
        team_id=mapping.team_id,
        team_name=mapping.team_name,
        team_role=mapping.team_role,
    )


def _token(token: ScimToken) -> ScimTokenView:
    return ScimTokenView(
        id=token.id,
        name=token.name,
        created_by=token.created_by,
        created_at=token.created_at,
        last_used_at=token.last_used_at,
    )


@router.get("", response_model=IdentityProviderView)
async def get_identity_provider(request: Request) -> IdentityProviderView:
    """What the identity provider's groups give here, and how it provisions people (admin/owner
    only)."""
    org_id, _, roles, db_mgr = _admin(request)
    people = await provisioning(db_mgr, org_id)
    async with db_mgr.session(tenant_org_id=org_id) as session:
        acts_as_owner = await may_act_on(session, org_id, roles, OWNER)
    return IdentityProviderView(
        acts_as_owner=acts_as_owner,
        openid_connect=OidcConfig.from_env() is not None,
        groups_claim=groups_claim(),
        mappings=[_mapping(m) for m in await list_mappings(db_mgr, org_id)],
        groups_seen=await groups_seen(db_mgr, org_id),
        scim_url=f"{public_origin(request)}/v1/scim/v2",
        scim_tokens=[_token(t) for t in await list_scim_tokens(db_mgr, org_id)],
        provisioned=ProvisionedCount(
            active=people.active, deactivated=people.deactivated, waiting=people.waiting
        ),
    )


@router.put("/group-mappings", response_model=GroupMappingSaved)
async def put_group_mapping(body: GroupMappingBody, request: Request) -> GroupMappingSaved:
    """Say what a group gives: a role in the organization, or a place in one team (admin/owner
    only; an owner, for the owner role).

    It replaces what the group gave there, and applies at once to the people who follow their
    groups. People whose role was set by hand keep it.
    """
    org_id, admin_id, roles, db_mgr = _admin(request)
    try:
        mapping_id, changes = await set_mapping(
            db_mgr,
            org_id,
            group=body.group,
            role=body.role,
            team_id=body.team_id,
            team_role=body.team_role,
            by=admin_id,
            roles=roles,
        )
    except MappingRefused as err:
        raise HTTPException(status_code=err.status_code, detail=str(err)) from err
    given = f"the role '{body.role}'" if body.role else f"team {body.team_id} ({body.team_role})"
    await AuditService(db_mgr).record(
        "settings_change",
        org_id=org_id,
        actor_user_id=admin_id,
        result_summary=f"the group '{body.group}' of the identity provider gives {given}",
        metadata={"mapping_id": mapping_id, **body.model_dump(exclude_none=True)},
    )
    await announce(db_mgr, org_id, changes, admin_id)
    return GroupMappingSaved(id=mapping_id, changed=len(changes))


@router.delete("/group-mappings/{mapping_id}", response_model=GroupMappingDeleted)
async def delete_group_mapping(mapping_id: str, request: Request) -> GroupMappingDeleted:
    """Take back what a group gives (admin/owner only; an owner, for the owner role)."""
    org_id, admin_id, roles, db_mgr = _admin(request)
    try:
        group, changes = await delete_mapping(db_mgr, org_id, mapping_id, roles=roles)
    except MappingRefused as err:
        raise HTTPException(status_code=err.status_code, detail=str(err)) from err
    await AuditService(db_mgr).record(
        "settings_change",
        org_id=org_id,
        actor_user_id=admin_id,
        result_summary=f"the group '{group}' of the identity provider gives this no more",
        metadata={"mapping_id": mapping_id},
    )
    await announce(db_mgr, org_id, changes, admin_id)
    return GroupMappingDeleted(changed=len(changes))


@router.post("/scim-tokens", response_model=CreatedScimToken, status_code=201)
async def post_scim_token(body: CreateScimTokenRequest, request: Request) -> CreatedScimToken:
    """Make a token for the identity provider to provision this organization's people with. Only
    an owner may, since it can remove anyone. It does not expire: revoke it to replace it."""
    org_id, admin_id, roles, db_mgr = _admin(request)
    name = body.name.strip()
    if not name or "\x00" in name:
        raise HTTPException(status_code=422, detail="Name the token.")
    try:
        made, token = await create_scim_token(db_mgr, org_id, name, by=admin_id, roles=roles)
    except ScimTokenRefused as err:
        raise HTTPException(status_code=err.status_code, detail=str(err)) from err
    await _audit_token(db_mgr, org_id, admin_id, "created", made)
    return CreatedScimToken(**_token(made).model_dump(), token=token)


@router.delete("/scim-tokens/{token_id}", response_model=RevokedScimToken)
async def delete_scim_token(token_id: str, request: Request) -> RevokedScimToken:
    """Revoke a token: the provider is refused at once. The people it provisioned stay as they
    are (admin/owner only)."""
    org_id, admin_id, _, db_mgr = _admin(request)
    revoked = await revoke_scim_token(db_mgr, org_id, token_id)
    if revoked is None:
        raise HTTPException(status_code=404, detail="Token not found.")
    await _audit_token(db_mgr, org_id, admin_id, "revoked", revoked)
    return RevokedScimToken(revoked=True)


async def _audit_token(db_mgr: Any, org_id: str, actor: str, what: str, token: ScimToken) -> None:
    await AuditService(db_mgr).record(
        "credential_change",
        org_id=org_id,
        actor_user_id=actor,
        result_summary=f"{what} the SCIM token '{token.name}'",
        metadata={"scim_token_id": token.id},
    )
