"""Missions: agent runs the platform starts on its own, and their runs.

A mission is owned like any shared object: whoever may see its owner sees it, whoever may manage
its owner changes, runs or deletes it, and changing its owner moves it (managing both sides).
Its agent must be one its runs may use (its owner's for a personal mission, a member of its
scope's for a shared one). Secrets (the mission's inbound webhook, a webhook delivery's signing
secret) are shown once, when made, and are sealed afterwards.

``POST /v1/webhooks/missions/{org}/{id}`` is the mission's own inbound webhook, only for a mission
with a ``webhook`` trigger, whose access policy says who may call it (``mission_calls``). The organization is in the path (it is not a secret) so the mission is read under its
row-level security, like any tenant's row.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import asdict, replace
from typing import Any

from fastapi import APIRouter, Header, HTTPException, Request
from pydantic import BaseModel, Field

from api.auth.access import _get_request_identity
from api.auth.roles import can_write
from api.db.session import current_tenant_org_id
from api.services.agent_access import AgentAccessDenied, may_use, mission_principal
from api.services.audit import AuditService
from api.services.client_address import client_address
from api.services.harness.admission import mission_harness_problem
from api.services.mission_calls import (
    SECRET_OF_MODE,
    Call,
    access_of,
    authorise,
    first_time,
    new_secret,
)
from api.services.mission_delays import delayed_run_store, start_or_delay
from api.services.mission_delivery import mission_store
from api.services.mission_records import RunStore
from api.services.mission_runs import RunOutcome, start_run
from api.services.missions import MissionError, check_webhook_urls
from api.services.ownership import (
    OwnershipError,
    manageable,
    owner_for_write,
    owner_of,
    request_viewer,
    visible,
)
from api.services.personas import get_persona
from api.services.repository_validation import (
    InvalidRepositoryError,
    parse_any_repository,
    validate_branch,
)
from api.services.settings import effective_settings
from api.services.sharing import members_by_id
from api.services.slack_bots import SlackBotStore
from api.services.starter_content import MISSION_PRESETS
from api.services.teams import list_teams
from specifications.interfaces.agent import PERMISSION_MODES
from specifications.interfaces.automation import (
    CALLED_SOURCES,
    DEFAULT_CHECK_NAME,
    DELIVERY_KINDS,
    MAX_ACCESS_SUBJECTS,
    MAX_CHECK_NAME_CHARS,
    MAX_DELIVERIES,
    MAX_IP_RANGES,
    MAX_PRE_CHECK_COMMAND_CHARS,
    MAX_PRE_CHECK_NAME_CHARS,
    MAX_PRE_CHECKS,
    MAX_REPOSITORIES,
    AccessMode,
    Delivery,
    DeliveryKind,
    Mission,
    MissionTrigger,
    PreCheck,
    TriggerAccess,
    TriggerEvent,
    TriggerFilter,
)
from specifications.interfaces.git_host import ForgeApiProtocol
from specifications.interfaces.harness import HarnessSpec
from specifications.interfaces.ownership import Viewer

router = APIRouter(prefix="/v1", tags=["Missions"])

MAX_INBOUND_BODY_BYTES = 64_000


class TriggerFilterBody(BaseModel):
    repositories: list[str] = Field(default_factory=list, max_length=50)
    labels: list[str] = Field(default_factory=list, max_length=50)
    branches: list[str] = Field(default_factory=list, max_length=50)
    topics: list[str] = Field(
        default_factory=list,
        max_length=50,
        description="Repository topics, any of which the repository carries (GitHub only)",
    )


class TriggerAccessBody(BaseModel):
    mode: AccessMode = Field(
        default="signature",
        description="signature: each call is signed with the mission's secret. url_secret: the "
        "address holds the secret. member: a member's API token",
    )
    ip_ranges: list[str] = Field(
        default_factory=list,
        max_length=MAX_IP_RANGES,
        description="Addresses or CIDR ranges calls must come from; empty: anywhere",
    )
    users: list[str] = Field(
        default_factory=list,
        max_length=MAX_ACCESS_SUBJECTS,
        description="member: the members who may call (ids)",
    )
    teams: list[str] = Field(
        default_factory=list,
        max_length=MAX_ACCESS_SUBJECTS,
        description="member: the teams whose members may call (ids); with no member and no "
        "team, every member who may write",
    )


class TriggerBody(BaseModel):
    source: str = Field(..., max_length=40)
    filter: TriggerFilterBody = Field(default_factory=TriggerFilterBody)
    schedule: str = Field(default="", max_length=120, description="Five-field cron (schedule)")
    timezone: str = Field(default="UTC", max_length=64)
    delay_minutes: int = Field(
        default=0,
        ge=0,
        le=1440,
        description="Minutes the run waits after the event (events and webhook only, 24 h max)",
    )
    access: TriggerAccessBody = Field(
        default_factory=TriggerAccessBody, description="Who may call the trigger (webhook)"
    )


class DeliveryBody(BaseModel):
    kind: str = Field(
        ...,
        description="session | chat | webhook | github_review | github_comment | github_check | "
        "pull_request",
    )
    bot_id: str = Field(default="", max_length=64)
    channel: str = Field(default="", max_length=64, description="Slack channel id (chat)")
    url: str = Field(default="", max_length=2000, description="https URL (webhook)")
    output_schema: dict[str, Any] = Field(
        default_factory=dict, description="JSON Schema the webhook's result follows"
    )
    optional: bool = Field(
        default=False, description="The run may end without it (it is then skipped, not failed)"
    )
    check_name: str = Field(
        default="",
        max_length=MAX_CHECK_NAME_CHARS,
        description=f"The check run's name (github_check; default {DEFAULT_CHECK_NAME})",
    )


class PreCheckBody(BaseModel):
    name: str = Field(..., min_length=1, max_length=MAX_PRE_CHECK_NAME_CHARS)
    command: str = Field(
        ...,
        min_length=1,
        max_length=MAX_PRE_CHECK_COMMAND_CHARS,
        description="Shell command run in the pull request's repository at its head, with "
        "BASE_SHA and HEAD_SHA set",
    )


class MissionBody(BaseModel):
    name: str = Field(..., min_length=1, max_length=120)
    instructions: str = Field(default="", max_length=20_000)
    scope: str = Field(default="user", description="Owner: 'user', 'team' or 'org'")
    team_id: str | None = None
    triggers: list[TriggerBody] = Field(default_factory=list, max_length=3)
    deliveries: list[DeliveryBody] = Field(default_factory=list, max_length=MAX_DELIVERIES)
    agent_id: str = Field(default="", max_length=64)
    permission_mode: str = Field(default="", max_length=16)
    model_tier: str = Field(default="", max_length=16)
    sandbox_type: str = Field(default="", max_length=64)
    mode: str = Field(default="work", max_length=16)
    auto_fix: bool = False
    git_repos: list[str] = Field(
        default_factory=list,
        max_length=MAX_REPOSITORIES,
        description="Repositories the runs work in (owner/name); an event's own comes first",
    )
    git_branch: str = Field(default="", max_length=255, description="Branch of the first one")
    github_write: bool = Field(
        default=False,
        description="Runs may change GitHub (push, open pull requests); needed by a "
        "pull_request delivery and auto_fix",
    )
    full_review: bool = Field(
        default=False,
        description="Review missions: every run reviews the whole pull request, not only the "
        "commits since the last review",
    )
    pre_checks: list[PreCheckBody] = Field(
        default_factory=list,
        max_length=MAX_PRE_CHECKS,
        description="Commands the platform runs on the pull request's head before the agent "
        "starts; one that fails fails the github_check delivery",
    )
    enabled: bool = True


class MissionPatch(BaseModel):
    enabled: bool


class SlackBindingView(BaseModel):
    channel: str = Field(description="The Slack channel id the runs read")
    name: str = Field(default="", description="The channel's name when it was bound")
    private: bool = Field(
        default=False,
        description="When one bound channel is private, the runs post only to bound channels",
    )
    bot_id: str
    bound_by: str = ""
    bound_at: int = 0


class MissionView(BaseModel):
    id: str
    name: str
    instructions: str
    scope: str
    user_id: str | None
    team_id: str | None
    triggers: list[TriggerBody]
    deliveries: list[DeliveryBody]
    agent_id: str
    permission_mode: str
    model_tier: str
    sandbox_type: str
    mode: str
    auto_fix: bool
    git_repos: list[str]
    git_branch: str
    github_write: bool
    full_review: bool
    pre_checks: list[PreCheckBody]
    enabled: bool
    run_as: str
    next_run_at: int | None
    last_run_at: int | None
    last_session_id: str | None
    last_status: str | None
    created_at: int
    updated_at: int
    can_manage: bool = False
    slack_bindings: list[SlackBindingView] = Field(
        default_factory=list,
        description="The Slack channels the mission is bound to, each with `bind <mission id>` "
        "run in it",
    )
    # The inbound webhook's path (``webhook`` trigger) and whether the delivery is signed.
    inbound_path: str | None = None
    has_inbound_secret: bool = False
    has_webhook_secret: bool = False


class CreatedMissionView(MissionView):
    # Shown once: the inbound webhook's signing secret, or the one its address ends with, and the
    # webhook delivery's signing secret.
    inbound_secret: str | None = None
    inbound_url_secret: str | None = None
    webhook_secret: str | None = None


class RunBody(BaseModel):
    text: str = Field(default="", max_length=8000, description="What this run is about")


class RunResult(BaseModel):
    status: str
    session_id: str = ""
    run_id: str = ""
    reason: str = ""
    starts_at: int | None = Field(
        default=None, description="When a delayed run starts (status 'scheduled'), epoch seconds"
    )


class RunView(BaseModel):
    id: str
    session_id: str
    source: str
    title: str
    status: str
    deliveries: list[dict[str, str]]
    started_at: int
    finished_at: int | None
    error: str | None = Field(default=None, description="Why a failed run failed")
    error_kind: str | None = Field(
        default=None, description="What kind of failure (a turn error kind: harness_auth, ...)"
    )


class PresetView(BaseModel):
    id: str
    name: str
    description: str
    mission: MissionBody


class RotatedSecret(BaseModel):
    which: str
    secret: str


# -- conversions -----------------------------------------------------------------------------


def _mission_from(body: MissionBody, org_id: str, base: Mission | None) -> Mission:
    triggers = tuple(
        MissionTrigger(
            source=t.source,
            filter=TriggerFilter(
                repositories=tuple(t.filter.repositories),
                labels=tuple(t.filter.labels),
                branches=tuple(t.filter.branches),
                topics=tuple(topic.strip().lower() for topic in t.filter.topics if topic.strip()),
            ),
            schedule=t.schedule.strip(),
            timezone=t.timezone or "UTC",
            delay_minutes=t.delay_minutes,
            access=TriggerAccess(
                mode=t.access.mode,
                ip_ranges=_unique(t.access.ip_ranges),
                users=_unique(t.access.users),
                teams=_unique(t.access.teams),
            ),
        )
        for t in body.triggers
    )
    deliveries = tuple(
        Delivery(
            kind=_kind(d.kind),
            bot_id=d.bot_id,
            channel=d.channel,
            url=d.url.strip(),
            output_schema=dict(d.output_schema),
            optional=d.optional,
            check_name=d.check_name.strip(),
        )
        for d in body.deliveries
    )
    base = base or Mission(id="", org_id=org_id, name="", instructions="")
    return replace(
        base,
        name=body.name,
        instructions=body.instructions,
        triggers=triggers,
        deliveries=deliveries or (Delivery("session"),),
        agent_id=body.agent_id,
        permission_mode=body.permission_mode,
        model_tier=body.model_tier,
        sandbox_type=body.sandbox_type,
        mode=body.mode,
        auto_fix=body.auto_fix,
        git_repos=tuple(body.git_repos),
        git_branch=body.git_branch,
        github_write=body.github_write,
        full_review=body.full_review,
        pre_checks=tuple(PreCheck(c.name, c.command) for c in body.pre_checks),
        enabled=body.enabled,
    )


def _unique(values: list[str]) -> tuple[str, ...]:
    return tuple(sorted({value.strip() for value in values if value.strip()}))


def _kind(value: str) -> DeliveryKind:
    for kind in DELIVERY_KINDS:
        if kind == value:
            return kind
    raise HTTPException(status_code=422, detail=f"Unknown delivery '{value}'.")


def _view(mission: Mission, viewer: Viewer, secrets: dict[str, str]) -> MissionView:
    inbound = any(t.source == "webhook" for t in mission.triggers)
    return MissionView(
        **{
            name: getattr(mission, name)
            for name in MissionView.model_fields
            if hasattr(mission, name)
            and name not in ("triggers", "deliveries", "slack_bindings", "pre_checks")
        },
        pre_checks=[PreCheckBody(**asdict(c)) for c in mission.pre_checks],
        slack_bindings=[SlackBindingView(**asdict(b)) for b in mission.slack_bindings],
        triggers=[
            TriggerBody(
                source=t.source,
                filter=TriggerFilterBody(**{k: list(v) for k, v in asdict(t.filter).items()}),
                schedule=t.schedule,
                timezone=t.timezone,
                delay_minutes=t.delay_minutes,
                access=TriggerAccessBody(**asdict(t.access)),
            )
            for t in mission.triggers
        ],
        deliveries=[DeliveryBody(**asdict(d)) for d in mission.deliveries],
        can_manage=manageable(mission, viewer),
        inbound_path=f"/v1/webhooks/missions/{mission.org_id}/{mission.id}" if inbound else None,
        has_inbound_secret=any(secrets.get(which) for which in SECRET_OF_MODE.values()),
        has_webhook_secret=bool(secrets.get("webhook")),
    )


# -- checks ----------------------------------------------------------------------------------


def _repository_name(raw: str, forge_of: Callable[[str], ForgeApiProtocol | None] | None) -> str:
    """``owner/name`` on GitHub, the https address on another forge."""
    repository = parse_any_repository(raw, forge_of)
    return repository.slug if repository.forge == "github" else repository.url.removesuffix(".git")


def _check_fields(
    body: MissionBody, forge_of: Callable[[str], ForgeApiProtocol | None] | None
) -> None:
    if body.permission_mode and body.permission_mode not in PERMISSION_MODES:
        raise HTTPException(
            status_code=422, detail=f"permission_mode must be one of: {', '.join(PERMISSION_MODES)}"
        )
    try:
        body.git_repos = [
            _repository_name(repository, forge_of)
            for repository in body.git_repos
            if repository.strip()
        ]
        if body.git_branch:
            body.git_branch = validate_branch(body.git_branch)
    except InvalidRepositoryError as err:
        raise HTTPException(status_code=422, detail=str(err)) from err


async def _check_channels(request: Request, mission: Mission) -> None:
    """A chat delivery may only post in a channel the organization lets the assistant post in."""
    channels = [d.channel for d in mission.deliveries if d.kind == "chat"]
    if not channels:
        return
    conf = await effective_settings(
        getattr(request.app.state, "db_manager", None), mission.org_id, "slack"
    )
    allowed = conf.get("outbound_channels") or []
    # ``*``: any channel the bot was invited to, which only Slack knows when the run reports.
    refused = [c for c in channels if allowed and "*" not in allowed and c not in allowed]
    if refused:
        raise HTTPException(
            status_code=422,
            detail=f"Channel {refused[0]} is not in the organization's Slack outbound channels.",
        )


async def _check_agent(
    request: Request, mission: Mission, viewer: Viewer, roles: list[str]
) -> None:
    """The person saving may use the agent, and so may the mission's runs."""
    if not mission.agent_id:
        return
    db_mgr = getattr(request.app.state, "db_manager", None)
    try:
        agent = await get_persona(
            db_mgr, mission.org_id, viewer.user_id, mission.agent_id, roles=roles
        )
    except AgentAccessDenied as err:
        raise HTTPException(status_code=403, detail=str(err)) from err
    if agent is None:
        raise HTTPException(status_code=422, detail="That agent does not exist.")
    runs_as = await mission_principal(
        db_mgr, mission.org_id, mission.scope, mission.user_id, mission.team_id, mission.run_as
    )
    if not await may_use(db_mgr, mission.org_id, runs_as, agent):
        raise HTTPException(
            status_code=422,
            detail=f'The mission\'s runs may not use "{agent.name}": grant it to its scope first.',
        )
    spec = HarnessSpec.from_mapping(agent.harness.model_dump()) if agent.harness else None
    if spec is not None and (problem := mission_harness_problem(spec, mission.scope)):
        raise HTTPException(status_code=422, detail=problem)


async def _check_callers(request: Request, mission: Mission) -> None:
    """The members and teams a trigger lets call it exist in the organization."""
    db_mgr = getattr(request.app.state, "db_manager", None)
    users = {u for t in mission.triggers for u in t.access.users}
    teams = {team for t in mission.triggers for team in t.access.teams}
    if teams - {team.id for team in await list_teams(db_mgr, mission.org_id)}:
        raise HTTPException(status_code=422, detail="A team allowed to call does not exist.")
    if db_mgr is not None and users:
        known = {m.user_id for m in await members_by_id(db_mgr, mission.org_id, sorted(users))}
        if users - known:
            raise HTTPException(
                status_code=422, detail="Someone allowed to call is not a member any more."
            )


def _new_secrets(mission: Mission, kept: dict[str, str]) -> tuple[dict[str, str], dict[str, str]]:
    """(secrets to store, plain ones to show once): the one each called trigger's access needs and
    a signing secret for a webhook delivery, each made the first time it is needed."""
    stored, shown = dict(kept), {}
    modes = {t.access.mode for t in mission.triggers if t.source in CALLED_SOURCES}
    needs = {which: mode in modes for mode, which in SECRET_OF_MODE.items()}
    needs["webhook"] = any(d.kind == "webhook" for d in mission.deliveries)
    for which, needed in needs.items():
        if needed and which not in stored:
            stored[which], shown[which] = new_secret(which)
        if not needed:
            stored.pop(which, None)
    return stored, shown


async def _managed(request: Request, mission_id: str) -> tuple[str, Viewer, Mission]:
    org_id, viewer = await request_viewer(request)
    mission = await mission_store(request.app).get(org_id, mission_id)
    if mission is None or not (visible(mission, viewer) or manageable(mission, viewer)):
        raise HTTPException(status_code=404, detail="Mission not found")
    if not manageable(mission, viewer):
        raise HTTPException(
            status_code=403, detail="Only those who manage this mission can do this."
        )
    return org_id, viewer, mission


# -- routes ----------------------------------------------------------------------------------


@router.get("/missions/presets", response_model=list[PresetView])
async def list_presets() -> list[PresetView]:
    """Starting points for usual missions (pull request review, CI fixes, digests, triage)."""
    return [
        PresetView(
            id=p.id, name=p.name, description=p.description, mission=MissionBody(**p.mission)
        )
        for p in MISSION_PRESETS
    ]


class CallerAddress(BaseModel):
    address: str = Field(description="The address this request is seen to come from")


@router.get("/missions/caller-address", response_model=CallerAddress)
async def caller_address(request: Request) -> CallerAddress:
    """The address the platform sees the caller at: what an IP range is checked against. A
    proxy's own address here means ``MAJORDOME_TRUSTED_PROXIES`` does not list that proxy."""
    _get_request_identity(request)
    return CallerAddress(address=client_address(request))


class ChatBotView(BaseModel):
    id: str
    name: str


@router.get("/missions/chat-bots", response_model=list[ChatBotView])
async def list_chat_bots(request: Request) -> list[ChatBotView]:
    """The organization's enabled Slack bots a chat delivery may name (ids and names only)."""
    org_id, _, _ = _get_request_identity(request)
    store = getattr(request.app.state, "slack_bot_store", None)
    if store is None:
        store = SlackBotStore(getattr(request.app.state, "db_manager", None))
    return [ChatBotView(id=b.id, name=b.name) for b in await store.list(org_id) if b.enabled]


@router.get("/missions", response_model=list[MissionView])
async def list_missions(request: Request) -> list[MissionView]:
    """The missions the caller may see: theirs, their teams' and the organization's."""
    org_id, viewer = await request_viewer(request)
    store = mission_store(request.app)
    return [
        _view(m, viewer, await store.secrets(org_id, m.id))
        for m in await store.all_for(org_id, viewer)
    ]


@router.get("/missions/{mission_id}", response_model=MissionView)
async def get_mission(mission_id: str, request: Request) -> MissionView:
    org_id, viewer = await request_viewer(request)
    store = mission_store(request.app)
    mission = await store.get(org_id, mission_id)
    if mission is None or not visible(mission, viewer):
        raise HTTPException(status_code=404, detail="Mission not found")
    return _view(mission, viewer, await store.secrets(org_id, mission_id))


@router.post("/missions", response_model=CreatedMissionView)
async def create_mission(body: MissionBody, request: Request) -> CreatedMissionView:
    """Create a mission for the caller, one of their teams or the organization."""
    org_id, user_id, roles = _get_request_identity(request)
    if not can_write(roles):
        raise HTTPException(status_code=403, detail="Forbidden: viewers cannot create missions")
    _, viewer = await request_viewer(request)
    _check_fields(body, getattr(getattr(request.app.state, "git_engine", None), "forge_of", None))
    mission = _mission_from(body, org_id, None)
    try:
        owner = await owner_for_write(
            getattr(request.app.state, "db_manager", None), org_id, viewer,
            scope=body.scope, team_id=body.team_id, current=None, what="missions",
        )  # fmt: skip
    except OwnershipError as err:
        raise err.as_http() from err
    mission = replace(
        mission, scope=owner.scope, user_id=owner.user_id, team_id=owner.team_id,
        created_by=user_id, run_as=owner.user_id or "",
    )  # fmt: skip
    await _check_agent(request, mission, viewer, roles)
    await _check_channels(request, mission)
    await _check_callers(request, mission)
    sealed, shown = _new_secrets(mission, {})
    try:
        await check_webhook_urls(mission)
        created = await mission_store(request.app).create(mission, sealed)
    except MissionError as err:
        raise HTTPException(status_code=422, detail=str(err)) from err
    view = _view(created, viewer, sealed)
    return CreatedMissionView(
        **view.model_dump(),
        inbound_secret=shown.get("inbound"),
        inbound_url_secret=shown.get("inbound_url"),
        webhook_secret=shown.get("webhook"),
    )


@router.put("/missions/{mission_id}", response_model=CreatedMissionView)
async def replace_mission(
    mission_id: str, body: MissionBody, request: Request
) -> CreatedMissionView:
    """Replace a mission; naming another owner moves it (managing both sides)."""
    org_id, viewer, current = await _managed(request, mission_id)
    _, _, roles = _get_request_identity(request)
    _check_fields(body, getattr(getattr(request.app.state, "git_engine", None), "forge_of", None))
    try:
        owner = await owner_for_write(
            getattr(request.app.state, "db_manager", None), org_id, viewer,
            scope=body.scope, team_id=body.team_id, current=owner_of(current), what="missions",
        )  # fmt: skip
    except OwnershipError as err:
        raise err.as_http() from err
    moved = (owner.scope, owner.team_id, owner.user_id) != (
        current.scope,
        current.team_id,
        current.user_id,
    )
    mission = replace(
        _mission_from(body, org_id, current),
        scope=owner.scope, user_id=owner.user_id, team_id=owner.team_id,
        # A shared mission's service member is its own; one moved to a person runs as them.
        run_as=owner.user_id or ("" if moved else current.run_as),
    )  # fmt: skip
    await _check_agent(request, mission, viewer, roles)
    await _check_channels(request, mission)
    await _check_callers(request, mission)
    store = mission_store(request.app)
    sealed, shown = _new_secrets(mission, await store.secrets(org_id, mission_id))
    try:
        await check_webhook_urls(mission)
        saved = await store.save(mission, sealed)
    except MissionError as err:
        raise HTTPException(status_code=422, detail=str(err)) from err
    view = _view(saved, viewer, sealed)
    return CreatedMissionView(
        **view.model_dump(),
        inbound_secret=shown.get("inbound"),
        inbound_url_secret=shown.get("inbound_url"),
        webhook_secret=shown.get("webhook"),
    )


@router.patch("/missions/{mission_id}", response_model=MissionView)
async def toggle_mission(mission_id: str, body: MissionPatch, request: Request) -> MissionView:
    """Switch a mission on or off."""
    org_id, viewer, mission = await _managed(request, mission_id)
    store = mission_store(request.app)
    try:
        saved = await store.save(replace(mission, enabled=body.enabled))
    except MissionError as err:
        raise HTTPException(status_code=422, detail=str(err)) from err
    return _view(saved, viewer, await store.secrets(org_id, mission_id))


@router.delete("/missions/{mission_id}")
async def delete_mission(mission_id: str, request: Request) -> dict[str, str]:
    org_id, _, mission = await _managed(request, mission_id)
    await mission_store(request.app).delete(org_id, mission.id)
    return {"status": "deleted"}


@router.delete("/missions/{mission_id}/slack-bindings/{channel}", response_model=MissionView)
async def unbind_mission_channel(mission_id: str, channel: str, request: Request) -> MissionView:
    """Stop the mission reading one of its bound Slack channels. Binding is done from the
    channel itself (`bind <mission id>`), which proves the person is in it; saving a mission
    never changes it."""
    org_id, viewer, mission = await _managed(request, mission_id)
    store = mission_store(request.app)
    if any(b.channel == channel for b in mission.slack_bindings):
        await store.change_bindings(
            org_id, mission.id, lambda now: tuple(b for b in now if b.channel != channel)
        )
        await AuditService(getattr(request.app.state, "db_manager", None)).record(
            "settings_change",
            org_id=org_id,
            actor_user_id=viewer.user_id,
            result_summary=f"slack unbind {channel} for mission {mission.id}",
            metadata={"action": "slack_unbind", "mission_id": mission.id, "slack_channel": channel},
        )
    updated = await store.get(org_id, mission.id) or mission
    return _view(updated, viewer, await store.secrets(org_id, mission.id))


@router.post("/missions/{mission_id}/secrets/{which}", response_model=RotatedSecret)
async def rotate_secret(mission_id: str, which: str, request: Request) -> RotatedSecret:
    """Replace the inbound webhook's signing secret (``inbound``) or the one its address ends with
    (``inbound_url``), or the webhook delivery's signing secret (``webhook``); the new one is
    shown once and the old one stops working at once."""
    org_id, _, mission = await _managed(request, mission_id)
    store = mission_store(request.app)
    kept = await store.secrets(org_id, mission_id)
    if which not in kept:
        raise HTTPException(status_code=404, detail="This mission has no such secret.")
    stored, plain = new_secret(which)
    await store.save(mission, {**kept, which: stored})
    return RotatedSecret(which=which, secret=plain)


@router.post("/missions/{mission_id}/run", response_model=RunResult)
async def run_mission_now(mission_id: str, body: RunBody, request: Request) -> RunResult:
    """Start a run now, without moving the schedule (``text``: what this run is about)."""
    _, viewer, mission = await _managed(request, mission_id)
    event = TriggerEvent(
        source="api",
        title=mission.name,
        body=body.text or f"Run of '{mission.name}' started by hand.",
        actor=viewer.user_id,
        trusted=True,
    )
    outcome = await start_run(request.app, mission, event)
    return _run_result(outcome)


def _run_result(outcome: RunOutcome) -> RunResult:
    return RunResult(
        status=outcome.status,
        session_id=outcome.session_id,
        run_id=outcome.run_id,
        reason=outcome.reason,
        starts_at=outcome.starts_at,
    )


@router.get("/missions/{mission_id}/runs", response_model=list[RunView])
async def list_runs(mission_id: str, request: Request) -> list[RunView]:
    """The mission's latest runs, newest first, with how each delivery went; runs still waiting
    for their trigger's delay come first, as ``scheduled`` with the time they start."""
    org_id, viewer = await request_viewer(request)
    mission = await mission_store(request.app).get(org_id, mission_id)
    if mission is None or not visible(mission, viewer):
        raise HTTPException(status_code=404, detail="Mission not found")
    waiting = await delayed_run_store(request.app).of_mission(org_id, mission_id)
    runs = await RunStore(getattr(request.app.state, "db_manager", None)).of_mission(
        org_id, mission_id
    )
    return [
        RunView(
            id=w.id, session_id="", source=w.event.source, title=w.event.title or mission.name,
            status="scheduled", deliveries=[], started_at=w.due_at, finished_at=None,
        )
        for w in reversed(waiting)
    ] + [
        RunView(
            id=r.id, session_id=r.session_id, source=r.source, title=r.title, status=r.status,
            deliveries=[dict(d) for d in r.deliveries], started_at=r.started_at,
            finished_at=r.finished_at, error=r.error, error_kind=r.error_kind,
        )
        for r in runs
    ]  # fmt: skip


async def _called_mission(
    request: Request, org_id: str, mission_id: str, source: str
) -> tuple[Mission, TriggerAccess, dict[str, str]]:
    """The mission an anonymous call names, its trigger's policy and its stored secrets."""
    store = mission_store(request.app)
    mission = await store.get(org_id, mission_id)
    access = access_of(mission, source) if mission is not None else None
    if mission is None or access is None:
        raise HTTPException(status_code=404, detail="Mission not found")
    return mission, access, await store.secrets(org_id, mission_id)


@router.post("/webhooks/missions/{org_id}/{mission_id}", response_model=RunResult)
@router.post("/webhooks/missions/{org_id}/{mission_id}/{url_secret}", response_model=RunResult)
async def inbound_webhook(
    org_id: str,
    mission_id: str,
    request: Request,
    url_secret: str = "",
    x_majordome_timestamp: str = Header(default="", alias="X-Majordome-Timestamp"),
    x_majordome_signature: str = Header(default="", alias="X-Majordome-Signature"),
    idempotency_key: str = Header(default="", alias="Idempotency-Key"),
) -> RunResult:
    """A mission's own webhook. Its trigger's access says how the caller proves itself: signed
    (``X-Majordome-Signature: sha256=<hex HMAC of "<timestamp>.<body>">`` with the mission's
    secret, and ``X-Majordome-Timestamp`` within five minutes), by the secret the address ends
    with, or by a member's API token (``Authorization: Bearer``). The JSON body is what the run is
    about (capped). A call already taken (the same signature or ``Idempotency-Key``, for a day)
    answers ``duplicate`` and starts nothing. A trigger with ``delay_minutes`` answers
    ``scheduled`` and starts the run once the delay is over."""
    raw = await request.body()
    if len(raw) > MAX_INBOUND_BODY_BYTES:
        raise HTTPException(status_code=413, detail="The body is over 64 KB.")
    call = Call(raw, url_secret, x_majordome_timestamp, x_majordome_signature, idempotency_key)
    token = current_tenant_org_id.set(org_id)
    try:
        mission, access, stored = await _called_mission(request, org_id, mission_id, "webhook")
        caller = await authorise(request, mission, access, stored, call)
        if not mission.enabled:
            return RunResult(status="ignored", reason="The mission is switched off.")
        try:
            text = json.dumps(json.loads(raw or b"{}"), indent=2)[:8000]
        except ValueError as err:
            raise HTTPException(status_code=422, detail="The body is not JSON.") from err
        db_mgr = getattr(request.app.state, "db_manager", None)
        if not await first_time(db_mgr, mission, access, call):
            return RunResult(status="duplicate", reason="This call was already taken.")
    finally:
        current_tenant_org_id.reset(token)
    event = TriggerEvent(
        source="webhook",
        title=mission.name,
        body=f"The mission's webhook was called with:\n```json\n{text}\n```",
        actor=caller.actor,
        trusted=True,
    )
    return _run_result(await start_or_delay(request.app, mission, event))
