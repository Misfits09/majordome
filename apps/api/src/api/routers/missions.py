"""Missions: agent runs the platform starts on its own, and their runs.

A mission is owned like any shared object: whoever may see its owner sees it, whoever may manage
its owner changes, runs or deletes it, and changing its owner moves it (managing both sides).
Its agent must be one its runs may use (its owner's for a personal mission, a member of its
scope's for a shared one). Secrets (the mission's inbound webhook, a webhook delivery's signing
secret) are shown once, when made, and are sealed afterwards.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import asdict, replace
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field

from api.auth.access import _get_request_identity
from api.auth.roles import require_writer
from api.services.agent_access import AgentAccessDenied, may_use, mission_principal
from api.services.audit import AuditService
from api.services.built_in_missions import is_built_in
from api.services.client_address import client_address
from api.services.harness.admission import mission_harness_problem
from api.services.mission_calls import (
    SECRET_OF_MODE,
    new_secret,
)
from api.services.mission_control import end_mission
from api.services.mission_credentials import needs_of
from api.services.mission_delivery import mission_store
from api.services.missions import (
    EDITABLE_FIELDS,
    OWNER_FIELDS,
    MissionError,
    check_webhook_urls,
    problems,
)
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
from api.services.sandbox_network import MISSION_NETWORK_ACCESS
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
    LIVE_SOURCE,
    MAX_ACCESS_SUBJECTS,
    MAX_CALLER_SERVERS,
    MAX_CHECK_NAME_CHARS,
    MAX_DELIVERIES,
    MAX_IP_RANGES,
    MAX_PRE_CHECK_COMMAND_CHARS,
    MAX_PRE_CHECK_NAME_CHARS,
    MAX_PRE_CHECKS,
    MAX_REPOSITORIES,
    AccessMode,
    CallerServer,
    Delivery,
    DeliveryKind,
    Mission,
    MissionTrigger,
    PreCheck,
    TriggerAccess,
    TriggerFilter,
)
from specifications.interfaces.git_host import ForgeApiProtocol
from specifications.interfaces.harness import HarnessSpec
from specifications.interfaces.live import LiveEvents, LiveOptions
from specifications.interfaces.ownership import Owner, Viewer

router = APIRouter(prefix="/v1", tags=["Missions"])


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


class LiveOptionsBody(BaseModel):
    ping_seconds: int = Field(default=20, description="Seconds between two pings (5 to 300)")
    allowed_misses: int = Field(
        default=2, description="Unanswered pings in a row before the caller is taken for gone"
    )
    grace_seconds: int = Field(
        default=15, description="How long the work goes on without its caller (0 to 600)"
    )
    resume_minutes: int = Field(
        default=60, description="How long a paused run can be resumed; 0: it ends instead"
    )
    events: LiveEvents = Field(
        default="status",
        description="What the caller is told: what the agent does, or also what it writes",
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
        default_factory=TriggerAccessBody, description="Who may call the trigger (webhook, live)"
    )
    live: LiveOptionsBody = Field(
        default_factory=LiveOptionsBody, description="How the caller stays connected (live)"
    )


class DeliveryBody(BaseModel):
    kind: str = Field(
        ...,
        description="session | caller | chat | webhook | github_review | github_comment | github_check | "
        "pull_request",
    )
    bot_id: str = Field(default="", max_length=64)
    channel: str = Field(default="", max_length=64, description="Slack channel id (chat)")
    url: str = Field(default="", max_length=2000, description="https URL (webhook)")
    output_schema: dict[str, Any] = Field(
        default_factory=dict, description="JSON Schema the result follows (webhook, caller)"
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


class CallerServerBody(BaseModel):
    server_id: str = Field(..., min_length=1, max_length=64, description="An MCP server's id")
    required: bool = Field(
        default=True, description="Refuse to start a run whose caller gives no credentials for it"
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
    network_access: str = Field(
        default="",
        max_length=16,
        description="What the runs' sandboxes reach: empty takes the organization's network "
        "access, 'trusted' narrows it to package registries and forges",
    )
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
    caller_servers: list[CallerServerBody] = Field(
        default_factory=list,
        max_length=MAX_CALLER_SERVERS,
        description="MCP servers whose credentials each run's caller provides; only a mission "
        "started by a webhook, a live call or Run now has some, and its sessions are visible to those who "
        "manage it and to the member who called",
    )
    enabled: bool = True


# The fields of a body that name the mission's owner.
_OWNER = frozenset({"scope", "team_id"})


class MissionPatch(MissionBody):
    """The fields of a mission to change; what is left out stays as it is."""

    name: str = Field(default="", min_length=1, max_length=120)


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
    network_access: str
    mode: str
    auto_fix: bool
    git_repos: list[str]
    git_branch: str
    github_write: bool
    full_review: bool
    pre_checks: list[PreCheckBody]
    caller_servers: list[CallerServerBody]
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
    # Where a live run is opened (``live`` trigger).
    live_path: str | None = None
    has_inbound_secret: bool = False
    built_in: bool = Field(
        default=False, description="Made by the platform: it can be changed and switched off only"
    )
    has_webhook_secret: bool = False


class CreatedMissionView(MissionView):
    # Shown once: the inbound webhook's signing secret, or the one its address ends with, and the
    # webhook delivery's signing secret.
    inbound_secret: str | None = None
    inbound_url_secret: str | None = None
    webhook_secret: str | None = None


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
            live=LiveOptions(**t.live.model_dump()),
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
        network_access=body.network_access,
        mode=body.mode,
        auto_fix=body.auto_fix,
        git_repos=tuple(body.git_repos),
        git_branch=body.git_branch,
        github_write=body.github_write,
        full_review=body.full_review,
        pre_checks=tuple(PreCheck(c.name, c.command) for c in body.pre_checks),
        caller_servers=tuple(CallerServer(s.server_id, s.required) for s in body.caller_servers),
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
    sources = {t.source for t in mission.triggers}
    address = f"missions/{mission.org_id}/{mission.id}"
    return MissionView(
        **{
            name: getattr(mission, name)
            for name in MissionView.model_fields
            if hasattr(mission, name)
            and name
            not in ("triggers", "deliveries", "slack_bindings", "pre_checks", "caller_servers")
        },
        pre_checks=[PreCheckBody(**asdict(c)) for c in mission.pre_checks],
        caller_servers=[CallerServerBody(**asdict(s)) for s in mission.caller_servers],
        slack_bindings=[SlackBindingView(**asdict(b)) for b in mission.slack_bindings],
        triggers=[
            TriggerBody(
                source=t.source,
                filter=TriggerFilterBody(**{k: list(v) for k, v in asdict(t.filter).items()}),
                schedule=t.schedule,
                timezone=t.timezone,
                delay_minutes=t.delay_minutes,
                access=TriggerAccessBody(**asdict(t.access)),
                live=LiveOptionsBody(**asdict(t.live)),
            )
            for t in mission.triggers
        ],
        deliveries=[DeliveryBody(**asdict(d)) for d in mission.deliveries],
        can_manage=manageable(mission, viewer),
        inbound_path=f"/v1/webhooks/{address}" if "webhook" in sources else None,
        live_path=f"/v1/live/{address}" if LIVE_SOURCE in sources else None,
        built_in=is_built_in(mission),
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
    if body.network_access not in MISSION_NETWORK_ACCESS:
        raise HTTPException(status_code=422, detail="network_access must be empty or 'trusted'")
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


async def _check_destinations(request: Request, mission: Mission) -> None:
    await _check_channels(request, mission)
    try:
        await check_webhook_urls(mission)
    except MissionError as err:
        raise HTTPException(status_code=422, detail=str(err)) from err


def _forges(request: Request) -> Callable[[str], ForgeApiProtocol | None] | None:
    return getattr(getattr(request.app.state, "git_engine", None), "forge_of", None)


async def _owned(
    request: Request, viewer: Viewer, mission: Mission, body: MissionBody, current: Owner | None
) -> Mission:
    """The mission with the owner the request names, once the caller may give it to them."""
    try:
        owner = await owner_for_write(
            getattr(request.app.state, "db_manager", None), mission.org_id, viewer,
            scope=body.scope, team_id=body.team_id, current=current, what="missions",
        )  # fmt: skip
    except OwnershipError as err:
        raise err.as_http() from err
    return replace(mission, scope=owner.scope, user_id=owner.user_id, team_id=owner.team_id)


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


async def _check_caller_servers(request: Request, mission: Mission) -> None:
    try:
        await needs_of(getattr(request.app.state, "db_manager", None), mission)
    except MissionError as err:
        raise HTTPException(status_code=422, detail=str(err)) from err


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


def _belongs_to_someone_else(mission: Mission, viewer: Viewer) -> bool:
    return mission.scope == "user" and mission.user_id != viewer.user_id


_OWNER_ONLY = (
    "Only its owner can change or run a personal mission: an administrator can switch it off, "
    "move it or delete it."
)


async def managed_mission(
    request: Request, mission_id: str, *, any_manager: bool = False
) -> tuple[str, Viewer, Mission]:
    """A mission the caller manages. Somebody else's personal mission runs as them: only
    ``any_manager`` (switching off, moving, deleting) lets an administrator through."""
    org_id, viewer = await request_viewer(request)
    mission = await mission_store(request.app).get(org_id, mission_id)
    if mission is None or not (visible(mission, viewer) or manageable(mission, viewer)):
        raise HTTPException(status_code=404, detail="Mission not found")
    if not manageable(mission, viewer):
        raise HTTPException(
            status_code=403, detail="Only those who manage this mission can do this."
        )
    if not any_manager and _belongs_to_someone_else(mission, viewer):
        raise HTTPException(status_code=403, detail=_OWNER_ONLY)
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
    require_writer(roles, "create missions")
    _, viewer = await request_viewer(request)
    _check_fields(body, _forges(request))
    mission = await _owned(request, viewer, _mission_from(body, org_id, None), body, None)
    mission = replace(mission, created_by=user_id, run_as=mission.user_id or "")
    await _check_agent(request, mission, viewer, roles)
    await _check_destinations(request, mission)
    await _check_callers(request, mission)
    await _check_caller_servers(request, mission)
    sealed, shown = _new_secrets(mission, {})
    try:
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


class MissionProblem(BaseModel):
    field: str = Field(description="The part that is wrong (`triggers.0`, `git_repos`), or empty")
    message: str


class MissionValidation(BaseModel):
    valid: bool
    problems: list[MissionProblem]


@router.post("/missions/validate", response_model=MissionValidation)
async def validate_mission(body: MissionBody, request: Request) -> MissionValidation:
    """Check a mission without saving it: everything that would make saving it fail, by field."""
    org_id, viewer = await request_viewer(request)
    _, _, roles = _get_request_identity(request)
    require_writer(roles, "create missions")
    found: list[MissionProblem] = []
    try:
        _check_fields(body, _forges(request))
    except HTTPException as err:
        found.append(MissionProblem(field="git_repos", message=str(err.detail)))
    mission = _mission_from(body, org_id, None)
    owner: list[MissionProblem] = []
    try:
        mission = await _owned(request, viewer, mission, body, None)
    except HTTPException as err:
        owner.append(MissionProblem(field="scope", message=str(err.detail)))
        mission = replace(mission, scope=body.scope)
    # After the owner: what a mission may deliver depends on whose it is.
    found += [MissionProblem(field=p.field, message=str(p)) for p in problems(mission)]
    found += owner
    checks = {
        "agent_id": _check_agent(request, mission, viewer, roles),
        "deliveries": _check_destinations(request, mission),
        "triggers": _check_callers(request, mission),
        "caller_servers": _check_caller_servers(request, mission),
    }
    for field, check in checks.items():
        try:
            await check
        except HTTPException as err:
            found.append(MissionProblem(field=field, message=str(err.detail)))
    return MissionValidation(valid=not found, problems=found)


@router.put("/missions/{mission_id}", response_model=CreatedMissionView)
async def replace_mission(
    mission_id: str, body: MissionBody, request: Request
) -> CreatedMissionView:
    """Replace a mission; naming another owner moves it (managing both sides). Left out,
    ``enabled`` stays as it is."""
    given = set(EDITABLE_FIELDS)
    return await _save_edit(
        mission_id,
        body,
        request,
        given if "enabled" in body.model_fields_set else given - {"enabled"},
    )


async def _save_edit(
    mission_id: str,
    body: MissionBody,
    request: Request,
    fields: set[str],
    *,
    any_manager: bool = False,
) -> CreatedMissionView:
    """Save ``fields`` of the mission as ``body`` describes it."""
    org_id, viewer, current = await managed_mission(request, mission_id, any_manager=any_manager)
    _, _, roles = _get_request_identity(request)
    _check_fields(body, _forges(request))
    mission = await _owned(
        request, viewer, _mission_from(body, org_id, current), body, owner_of(current)
    )
    moved = owner_of(mission) != owner_of(current)
    # A shared mission's service member is its own; one moved to a person runs as them.
    mission = replace(mission, run_as=mission.user_id or ("" if moved else current.run_as))
    await _check_agent(request, mission, viewer, roles)
    await _check_destinations(request, mission)
    await _check_callers(request, mission)
    await _check_caller_servers(request, mission)
    shown: dict[str, str] = {}

    def secrets_for(edited: Mission, kept: dict[str, str]) -> dict[str, str]:
        sealed, new = _new_secrets(edited, kept)
        shown.update(new)
        return sealed

    store = mission_store(request.app)
    try:
        saved = await store.save(mission, secrets_for, only=fields)
    except MissionError as err:
        raise HTTPException(status_code=422, detail=str(err)) from err
    view = _view(saved, viewer, await store.secrets(org_id, mission_id))
    return CreatedMissionView(
        **view.model_dump(),
        inbound_secret=shown.get("inbound"),
        inbound_url_secret=shown.get("inbound_url"),
        webhook_secret=shown.get("webhook"),
    )


@router.patch("/missions/{mission_id}", response_model=CreatedMissionView)
async def change_mission(
    mission_id: str, body: MissionPatch, request: Request
) -> CreatedMissionView:
    """Change some fields of a mission (`{"enabled": false}` switches it off). A list
    (`triggers`, `deliveries`) is replaced whole."""
    org_id, viewer, mission = await managed_mission(request, mission_id, any_manager=True)
    changes = body.model_dump(include=body.model_fields_set)
    others = _belongs_to_someone_else(mission, viewer)
    if others and (set(changes) - _OWNER - {"enabled"} or changes.get("enabled")):
        raise HTTPException(status_code=403, detail=_OWNER_ONLY)
    store = mission_store(request.app)
    stored = await store.secrets(org_id, mission_id)
    if set(changes) - {"enabled"}:
        kept = _view(mission, viewer, stored).model_dump(include=set(MissionBody.model_fields))
        fields = {f for name in changes for f in (OWNER_FIELDS if name in _OWNER else {name})}
        return await _save_edit(
            mission_id, MissionBody(**{**kept, **changes}), request, fields, any_manager=others
        )
    # Switching a mission off must work even when something else about it is no longer accepted
    # (an agent its runs lost, a schedule): only this field is written.
    try:
        saved = await store.switch(org_id, mission_id, changes.get("enabled", mission.enabled))
    except MissionError as err:
        raise HTTPException(status_code=422, detail=str(err)) from err
    return CreatedMissionView(**_view(saved or mission, viewer, stored).model_dump())


@router.delete("/missions/{mission_id}")
async def delete_mission(mission_id: str, request: Request) -> dict[str, str]:
    """Delete a mission. Its waiting runs are withdrawn and its running ones stopped first (a
    required check reports `failure`)."""
    _, _, mission = await managed_mission(request, mission_id, any_manager=True)
    if is_built_in(mission):
        raise HTTPException(
            status_code=409,
            detail="The built-in mission comes back with the next event: switch it off instead.",
        )
    if not await end_mission(request.app, mission):
        raise HTTPException(
            status_code=409, detail="The mission's runs are still ending: try again in a moment."
        )
    return {"status": "deleted"}


@router.delete("/missions/{mission_id}/slack-bindings/{channel}", response_model=MissionView)
async def unbind_mission_channel(mission_id: str, channel: str, request: Request) -> MissionView:
    """Stop the mission reading one of its bound Slack channels. Binding is done from the
    channel itself (`bind <mission id>`), which proves the person is in it; saving a mission
    never changes it."""
    org_id, viewer, mission = await managed_mission(request, mission_id)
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
    org_id, _, mission = await managed_mission(request, mission_id)
    store = mission_store(request.app)
    stored, plain = new_secret(which)
    if not await store.set_secret(org_id, mission.id, which, stored):
        raise HTTPException(status_code=404, detail="This mission has no such secret.")
    return RotatedSecret(which=which, secret=plain)
