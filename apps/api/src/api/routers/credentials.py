"""Model provider credentials of the organization and of each member.

Every change (create, rotate, update, delete) is audited for organization, team *and* member
credentials, with the fingerprint, never the secret. A member credential can be shared with
organization or team agents only by its owner; whoever manages the agent then binds it. A
team's credentials are managed by the team's administrators (and the organization's).
"""

import logging
import os
from typing import Literal

from agent_core.tools.safe_http import resolve_public_target
from config_engine.crypto import CredentialCipher
from fastapi import APIRouter, HTTPException, Request
from llm_gateway import PROVIDER_KEY_ENV_VARS
from pydantic import BaseModel, Field

from api.auth.access import _get_request_identity, _require_admin
from api.auth.capabilities import Capability, require
from api.auth.roles import require_writer
from api.services.audit import AuditService
from api.services.model_credentials import (
    HARNESS_ONLY_KINDS,
    CredentialChanges,
    EndpointAuthor,
    EndpointChangeNeedsKeyError,
    ModelCredentialStore,
    NewCredential,
    StoredCredential,
)
from api.services.ownership import owner_of, request_viewer
from api.services.personas import RESERVED_IDS, get_persona
from api.services.settings import effective_settings
from api.services.teams import get_team
from specifications.interfaces.ownership import Owner, Viewer, can_manage

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/v1", tags=["Model credentials"])


class CredentialView(BaseModel):
    id: str
    label: str
    provider: str
    kind: str
    owner: Literal["org", "team", "user"]
    owner_user_id: str | None = None
    team_id: str | None = None
    fingerprint: str = Field(..., description="A preview of the key, never the key itself")
    api_base: str | None = None
    default_for_provider: bool
    restricted_to_agents: bool
    shared_with_org_agents: list[str]
    created_at: int
    updated_at: int


class CreateCredentialRequest(BaseModel):
    provider: str = Field(..., min_length=1, max_length=50)
    api_key: str = Field(..., min_length=8, max_length=500, description="The provider API key")
    label: str = Field(default="", max_length=255)
    api_base: str | None = Field(
        default=None,
        max_length=500,
        description="Endpoint for self-hosted or proxied providers (Ollama, vLLM, ...)",
    )
    default_for_provider: bool = True
    restricted_to_agents: bool = Field(
        default=False,
        description="Skip it in the default chain: only the agents bound to it use it (admins)",
    )


class UpdateCredentialRequest(BaseModel):
    label: str | None = Field(default=None, max_length=255)
    api_base: str | None = Field(default=None, max_length=500)
    clear_api_base: bool = False
    api_key: str | None = Field(
        default=None,
        min_length=8,
        max_length=500,
        description="The key again: required to change or clear the endpoint",
    )
    default_for_provider: bool | None = None
    restricted_to_agents: bool | None = None
    shared_with_org_agents: list[str] | None = Field(
        default=None, description="Organization agents that may use this member credential"
    )


class RotateCredentialRequest(BaseModel):
    api_key: str = Field(..., min_length=8, max_length=500)


class OrgCredentialList(BaseModel):
    credentials: list[CredentialView]
    # Member credentials their owners shared with organization agents (bindable by admins).
    shared_by_members: list[CredentialView]


class PlatformKeyView(BaseModel):
    provider: str = Field(..., description="The provider the deployment's key is for")
    env_var: str = Field(..., description="The environment variable that carries the key")
    fingerprint: str = Field(..., description="A preview of the key, never the key itself")


def credential_store(request: Request) -> ModelCredentialStore:
    store: ModelCredentialStore | None = getattr(request.app.state, "model_credentials", None)
    return (
        store
        if store is not None
        else ModelCredentialStore(getattr(request.app.state, "db_manager", None))
    )


def _view(item: StoredCredential) -> CredentialView:
    return CredentialView(
        id=item.id,
        label=item.label,
        provider=item.provider,
        kind=item.kind,
        owner=item.owner,
        owner_user_id=item.owner_user_id,
        team_id=item.team_id,
        fingerprint=item.fingerprint,
        api_base=item.api_base,
        default_for_provider=item.default_for_provider,
        restricted_to_agents=item.restricted_to_agents,
        shared_with_org_agents=list(item.shared_with_org_agents),
        created_at=item.created_at,
        updated_at=item.updated_at,
    )


async def _audit(
    request: Request, org_id: str, actor: str, summary: str, item: StoredCredential
) -> None:
    await AuditService(getattr(request.app.state, "db_manager", None)).record(
        "credential_change",
        org_id=org_id,
        actor_user_id=actor,
        result_summary=summary,
        metadata={
            "credential_id": item.id,
            "provider": item.provider,
            "owner": item.owner,
            "team_id": item.team_id,
            "fingerprint": item.fingerprint,
            "api_base": item.api_base,
        },
    )


def _endpoint_author(viewer: Viewer) -> EndpointAuthor:
    """A team administrator's key points at public endpoints, like a member's."""
    return "admin" if viewer.is_org_admin else "member"


async def _apply_changes(
    request: Request, org_id: str, credential_id: str, changes: CredentialChanges
) -> StoredCredential:
    try:
        updated = await credential_store(request).update(org_id, credential_id, changes)
    except EndpointChangeNeedsKeyError as err:
        raise HTTPException(status_code=422, detail=str(err)) from err
    if updated is None:
        raise HTTPException(status_code=404, detail="Credential not found")
    return updated


async def _validate_api_base(api_base: str | None, author: EndpointAuthor) -> None:
    """Members and team administrators may only point a key at public endpoints; organization
    administrators are trusted to name internal ones (a private vLLM or Ollama), which is the
    main reason to set a base URL. Calls check a member's or a team's again."""
    if not api_base or author == "admin":
        return
    try:
        await resolve_public_target(api_base)
    except Exception as err:
        raise HTTPException(status_code=422, detail=f"api_base rejected: {err}") from err


async def _member_keys_mode(request: Request, org_id: str) -> str:
    models = await effective_settings(
        getattr(request.app.state, "db_manager", None), org_id, "models"
    )
    return str(models.get("member_keys") or "preferred")


async def _own(request: Request, org_id: str, user_id: str, credential_id: str) -> StoredCredential:
    found = await credential_store(request).get(org_id, credential_id)
    if found is None or found.owner_kind != "member" or found.owner_user_id != user_id:
        raise HTTPException(status_code=404, detail="Credential not found")
    return found


async def _org(request: Request, org_id: str, credential_id: str) -> StoredCredential:
    found = await credential_store(request).get(org_id, credential_id)
    if found is None or found.owner_kind != "org":
        raise HTTPException(status_code=404, detail="Credential not found")
    return found


# -- a member's own credentials -----------------------------------------------------------


@router.get("/user/credentials", response_model=list[CredentialView])
async def list_my_credentials(request: Request) -> list[CredentialView]:
    """The signed-in member's own provider credentials (fingerprints only)."""
    org_id, user_id, _ = _get_request_identity(request)
    # Subscriptions are managed under /v1/harness/subscriptions: they are no API key.
    return [
        _view(c)
        for c in await credential_store(request).list(
            org_id, owner_user_id=user_id, owner_kind="member"
        )
        if c.kind not in HARNESS_ONLY_KINDS
    ]


@router.post("/user/credentials", response_model=CredentialView)
async def create_my_credential(body: CreateCredentialRequest, request: Request) -> CredentialView:
    """Store a provider key of the member's own (needs the ``bring_own_keys`` capability)."""
    org_id, user_id, _ = await require(request, Capability.BRING_OWN_KEYS)
    if await _member_keys_mode(request, org_id) == "off":
        raise HTTPException(
            status_code=403, detail="Your organization does not use members' own keys."
        )
    await _validate_api_base(body.api_base, "member")
    created = await credential_store(request).create(
        org_id,
        NewCredential(
            owner_kind="member",
            api_base_set_by="member",
            owner_user_id=user_id,
            provider=body.provider,
            api_key=body.api_key,
            label=body.label,
            api_base=body.api_base,
            default_for_provider=body.default_for_provider,
        ),
    )
    await _audit(request, org_id, user_id, f"added a {body.provider} key of their own", created)
    return _view(created)


@router.patch("/user/credentials/{credential_id}", response_model=CredentialView)
async def update_my_credential(
    credential_id: str, body: UpdateCredentialRequest, request: Request
) -> CredentialView:
    """Rename, re-point, make default, or share with organization agents (the owner only)."""
    org_id, user_id, roles = _get_request_identity(request)
    require_writer(roles, "change credentials")
    current = await _own(request, org_id, user_id, credential_id)
    if current.kind in HARNESS_ONLY_KINDS:
        raise HTTPException(
            status_code=422,
            detail="A subscription is personal: it cannot be shared, made a default or re-pointed.",
        )
    await _validate_api_base(body.api_base, "member")
    updated = await _apply_changes(
        request,
        org_id,
        credential_id,
        CredentialChanges(
            label=body.label,
            api_base=body.api_base,
            clear_api_base=body.clear_api_base,
            api_key=body.api_key,
            api_base_set_by="member",
            default_for_provider=body.default_for_provider,
            shared_with_org_agents=tuple(dict.fromkeys(body.shared_with_org_agents))
            if body.shared_with_org_agents is not None
            else None,
        ),
    )
    summary = "updated their own credential"
    if set(updated.shared_with_org_agents) != set(current.shared_with_org_agents):
        summary = "changed which organization agents may use their credential"
    await _audit(request, org_id, user_id, summary, updated)
    return _view(updated)


@router.post("/user/credentials/{credential_id}/rotate", response_model=CredentialView)
async def rotate_my_credential(
    credential_id: str, body: RotateCredentialRequest, request: Request
) -> CredentialView:
    org_id, user_id, roles = _get_request_identity(request)
    require_writer(roles, "change credentials")
    await _own(request, org_id, user_id, credential_id)
    rotated = await credential_store(request).rotate(org_id, credential_id, body.api_key)
    if rotated is None:
        raise HTTPException(status_code=404, detail="Credential not found")
    await _audit(request, org_id, user_id, "rotated their own credential", rotated)
    return _view(rotated)


@router.delete("/user/credentials/{credential_id}")
async def delete_my_credential(credential_id: str, request: Request) -> dict[str, bool]:
    org_id, user_id, roles = _get_request_identity(request)
    require_writer(roles, "change credentials")
    await _own(request, org_id, user_id, credential_id)
    removed = await credential_store(request).delete(org_id, credential_id)
    if removed is not None:
        await _audit(request, org_id, user_id, "removed their own credential", removed)
    return {"deleted": removed is not None}


# -- the organization's credentials -------------------------------------------------------


@router.get("/admin/credentials", response_model=OrgCredentialList)
async def list_org_credentials(request: Request) -> OrgCredentialList:
    """The organization's credentials, and members' credentials shared with its agents."""
    org_id, _, _ = _require_admin(request)
    everything = await credential_store(request).list(org_id)
    return OrgCredentialList(
        credentials=[_view(c) for c in everything if c.owner_kind == "org"],
        shared_by_members=[
            _view(c) for c in everything if c.owner_kind == "member" and c.shared_with_org_agents
        ],
    )


@router.get("/admin/credentials/platform", response_model=list[PlatformKeyView])
async def list_platform_credentials(request: Request) -> list[PlatformKeyView]:
    """Providers whose key the deployment itself holds in the environment (administrators).

    Members use these when neither they nor the organization stored a key; an organization key
    for the same provider replaces the deployment's for this organization only.
    """
    _require_admin(request)
    return [
        PlatformKeyView(
            provider=provider,
            env_var=env_var,
            fingerprint=CredentialCipher.fingerprint(os.environ[env_var]),
        )
        for provider, env_var in PROVIDER_KEY_ENV_VARS.items()
        if os.environ.get(env_var, "").strip()
    ]


@router.post("/admin/credentials", response_model=CredentialView)
async def create_org_credential(body: CreateCredentialRequest, request: Request) -> CredentialView:
    """Add an organization credential; a restricted one serves only the agents bound to it."""
    org_id, admin_id, _ = _require_admin(request)
    await _validate_api_base(body.api_base, "admin")
    created = await credential_store(request).create(
        org_id,
        NewCredential(
            owner_kind="org",
            api_base_set_by="admin",
            owner_user_id=None,
            provider=body.provider,
            api_key=body.api_key,
            label=body.label,
            api_base=body.api_base,
            default_for_provider=body.default_for_provider,
            restricted_to_agents=body.restricted_to_agents,
        ),
    )
    await _audit(request, org_id, admin_id, f"added an organization {body.provider} key", created)
    return _view(created)


@router.patch("/admin/credentials/{credential_id}", response_model=CredentialView)
async def update_org_credential(
    credential_id: str, body: UpdateCredentialRequest, request: Request
) -> CredentialView:
    org_id, admin_id, _ = _require_admin(request)
    await _org(request, org_id, credential_id)
    if body.shared_with_org_agents is not None:
        raise HTTPException(
            status_code=422, detail="Organization credentials are bound on the agent instead."
        )
    await _validate_api_base(body.api_base, "admin")
    updated = await _apply_changes(
        request,
        org_id,
        credential_id,
        CredentialChanges(
            label=body.label,
            api_base=body.api_base,
            clear_api_base=body.clear_api_base,
            api_key=body.api_key,
            api_base_set_by="admin",
            default_for_provider=body.default_for_provider,
            restricted_to_agents=body.restricted_to_agents,
        ),
    )
    await _audit(request, org_id, admin_id, "updated an organization credential", updated)
    return _view(updated)


@router.post("/admin/credentials/{credential_id}/rotate", response_model=CredentialView)
async def rotate_org_credential(
    credential_id: str, body: RotateCredentialRequest, request: Request
) -> CredentialView:
    org_id, admin_id, _ = _require_admin(request)
    await _org(request, org_id, credential_id)
    rotated = await credential_store(request).rotate(org_id, credential_id, body.api_key)
    if rotated is None:
        raise HTTPException(status_code=404, detail="Credential not found")
    await _audit(request, org_id, admin_id, "rotated an organization credential", rotated)
    return _view(rotated)


@router.delete("/admin/credentials/{credential_id}")
async def delete_org_credential(credential_id: str, request: Request) -> dict[str, bool]:
    """Remove an organization credential; agents bound to it fail with "credential withdrawn"."""
    org_id, admin_id, _ = _require_admin(request)
    await _org(request, org_id, credential_id)
    removed = await credential_store(request).delete(org_id, credential_id)
    if removed is not None:
        await _audit(request, org_id, admin_id, "removed an organization credential", removed)
    return {"deleted": removed is not None}


# -- a team's credentials -----------------------------------------------------------------


async def _team_manager(request: Request, team_id: str) -> tuple[str, Viewer]:
    """The organization and caller, when the caller manages ``team_id`` (403/404 otherwise)."""
    org_id, viewer = await request_viewer(request)
    if await get_team(getattr(request.app.state, "db_manager", None), org_id, team_id) is None:
        raise HTTPException(status_code=404, detail="Team not found.")
    if not can_manage(viewer, Owner("team", team_id=team_id)):
        raise HTTPException(status_code=403, detail="Only the team's administrators can do this.")
    return org_id, viewer


async def _team_key(
    request: Request, org_id: str, team_id: str, credential_id: str
) -> StoredCredential:
    found = await credential_store(request).get(org_id, credential_id)
    if found is None or found.owner_kind != "team" or found.team_id != team_id:
        raise HTTPException(status_code=404, detail="Credential not found")
    return found


@router.get("/teams/{team_id}/credentials", response_model=list[CredentialView])
async def list_team_credentials(team_id: str, request: Request) -> list[CredentialView]:
    """The team's provider keys (fingerprints only; its administrators)."""
    org_id, _ = await _team_manager(request, team_id)
    found = await credential_store(request).list(org_id, owner_kind="team", team_id=team_id)
    return [_view(c) for c in found]


@router.post("/teams/{team_id}/credentials", response_model=CredentialView)
async def create_team_credential(
    team_id: str, body: CreateCredentialRequest, request: Request
) -> CredentialView:
    """Add a team key: the team's agents use it before the organization's."""
    org_id, viewer = await _team_manager(request, team_id)
    await _validate_api_base(body.api_base, _endpoint_author(viewer))
    created = await credential_store(request).create(
        org_id,
        NewCredential(
            owner_kind="team",
            api_base_set_by=_endpoint_author(viewer),
            owner_user_id=None,
            team_id=team_id,
            provider=body.provider,
            api_key=body.api_key,
            label=body.label,
            api_base=body.api_base,
            default_for_provider=body.default_for_provider,
            restricted_to_agents=body.restricted_to_agents,
        ),
    )
    await _audit(request, org_id, viewer.user_id, f"added a team {body.provider} key", created)
    return _view(created)


@router.patch("/teams/{team_id}/credentials/{credential_id}", response_model=CredentialView)
async def update_team_credential(
    team_id: str, credential_id: str, body: UpdateCredentialRequest, request: Request
) -> CredentialView:
    org_id, viewer = await _team_manager(request, team_id)
    await _team_key(request, org_id, team_id, credential_id)
    if body.shared_with_org_agents is not None:
        raise HTTPException(
            status_code=422, detail="Team credentials are bound on the agent instead."
        )
    await _validate_api_base(body.api_base, _endpoint_author(viewer))
    updated = await _apply_changes(
        request,
        org_id,
        credential_id,
        CredentialChanges(
            label=body.label,
            api_base=body.api_base,
            clear_api_base=body.clear_api_base,
            api_key=body.api_key,
            api_base_set_by=_endpoint_author(viewer),
            default_for_provider=body.default_for_provider,
            restricted_to_agents=body.restricted_to_agents,
        ),
    )
    await _audit(request, org_id, viewer.user_id, "updated a team credential", updated)
    return _view(updated)


@router.post("/teams/{team_id}/credentials/{credential_id}/rotate", response_model=CredentialView)
async def rotate_team_credential(
    team_id: str, credential_id: str, body: RotateCredentialRequest, request: Request
) -> CredentialView:
    org_id, viewer = await _team_manager(request, team_id)
    await _team_key(request, org_id, team_id, credential_id)
    rotated = await credential_store(request).rotate(org_id, credential_id, body.api_key)
    if rotated is None:
        raise HTTPException(status_code=404, detail="Credential not found")
    await _audit(request, org_id, viewer.user_id, "rotated a team credential", rotated)
    return _view(rotated)


@router.delete("/teams/{team_id}/credentials/{credential_id}")
async def delete_team_credential(
    team_id: str, credential_id: str, request: Request
) -> dict[str, bool]:
    """Remove a team key; agents bound to it fail with "credential withdrawn"."""
    org_id, viewer = await _team_manager(request, team_id)
    await _team_key(request, org_id, team_id, credential_id)
    removed = await credential_store(request).delete(org_id, credential_id)
    if removed is not None:
        await _audit(request, org_id, viewer.user_id, "removed a team credential", removed)
    return {"deleted": removed is not None}


# -- what an agent may be bound to -------------------------------------------------------


@router.get("/agents/{agent_id}/bindable-credentials", response_model=list[CredentialView])
async def bindable_credentials(agent_id: str, request: Request) -> list[CredentialView]:
    """The keys the caller may bind on this agent (fingerprints only), by the agent's owner:

    * personal agent: its owner's own keys;
    * team agent: the team's keys, members' keys shared with this agent, and, for an
      organization administrator, the organization's;
    * organization agent: the organization's keys and members' keys shared with this agent
      (administrators).
    """
    org_id, viewer = await request_viewer(request)
    _, _, roles = _get_request_identity(request)
    db_mgr = getattr(request.app.state, "db_manager", None)
    agent = await get_persona(
        db_mgr, org_id, viewer.user_id, agent_id, roles=roles, enforce_access=False
    )
    if agent is None:
        raise HTTPException(status_code=404, detail="Agent not found")
    owner = owner_of(agent) if agent.id not in RESERVED_IDS else Owner("org")
    if not can_manage(viewer, owner):
        raise HTTPException(status_code=403, detail="You cannot change this agent.")
    everything = await credential_store(request).list(org_id)
    return [_view(c) for c in everything if _bindable(c, agent.id, owner, viewer)]


def _bindable(item: StoredCredential, agent_id: str, owner: Owner, viewer: Viewer) -> bool:
    if owner.scope == "user":
        return item.owner_kind == "member" and item.owner_user_id == owner.user_id
    if item.owner_kind == "member":
        return agent_id in item.shared_with_org_agents
    if item.owner_kind == "team":
        return owner.scope == "team" and item.team_id == owner.team_id
    return viewer.is_org_admin
