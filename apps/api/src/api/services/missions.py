"""Missions: agent runs the platform starts on its own (``specifications.interfaces.automation``).

A mission is owned like any shared object (a member, a team or the organization) and runs as
an ordinary session. A personal mission runs as its owner; a team's or the organization's runs as
its own service member (``mission_<id>``), a member of the organization (and of the team) with
the plain member role, so it can do what the scope lets any member do and nothing a person who
merely triggered it could add. Scheduling is conservative: a minimum interval, caps per member
and per organization, and an atomic claim so a firing starts exactly one run however many API
replicas are running.
"""

from __future__ import annotations

import hashlib
import logging
import re
import time
import uuid
from collections.abc import Callable, Collection, Iterator
from dataclasses import asdict, replace
from functools import partial
from typing import Any

import jsonschema
from agent_core.tools.safe_http import UnsafeURLError, resolve_public_target
from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert

from api.auth.user_ids import SERVICE_MEMBER_PREFIX
from api.db.models import (
    MissionDelayedRunModel,
    MissionModel,
    MissionRunModel,
    OrganizationModel,
)
from api.db.session import DatabaseSessionManager
from api.services.client_address import parse_network
from api.services.mission_checks import may_report_check
from api.services.mission_delayed import DelayedRunStore, row_of, scheduled_run
from api.services.mission_schedule import MissionError as MissionError
from api.services.mission_schedule import check_schedule, next_firing
from api.services.ownership import owner_of
from api.services.teams import note_memory_owned
from specifications.interfaces.automation import (
    ACCESS_MODES,
    CALLED_SOURCES,
    DELAYABLE_SOURCES,
    DELIVERY_KINDS,
    ITEM_DELIVERIES,
    ITEM_SOURCES,
    LIVE_SOURCE,
    MAX_ACCESS_SUBJECTS,
    MAX_CALLER_SERVERS,
    MAX_CHECK_NAME_CHARS,
    MAX_DELIVERIES,
    MAX_IP_RANGES,
    MAX_OUTPUT_SCHEMA_CHARS,
    MAX_PRE_CHECK_COMMAND_CHARS,
    MAX_PRE_CHECK_NAME_CHARS,
    MAX_PRE_CHECKS,
    MAX_REPOSITORIES,
    MAX_TRIGGER_DELAY_MINUTES,
    MAX_TRIGGERS,
    MISSION_MODES,
    MODEL_TIERS,
    OPEN_RUN_STATUSES,
    REQUEST_SOURCES,
    REVIEW_SOURCES,
    SHAPED_DELIVERIES,
    TRIGGER_SOURCES,
    CallerServer,
    Delivery,
    Mission,
    MissionTrigger,
    PreCheck,
    SlackBinding,
    TriggerAccess,
    TriggerEvent,
    TriggerFilter,
    matches,
)
from specifications.interfaces.live import LIVE_BOUNDS, LIVE_EVENTS, LiveOptions
from specifications.interfaces.ownership import Viewer, can_see

logger = logging.getLogger(__name__)

MAX_MISSIONS_PER_USER = 20
MAX_MISSIONS_PER_ORG = 200
MAX_INSTRUCTIONS_CHARS = 20_000
# Sources whose events name an item (a pull request, an issue) a delivery can post on.
_SLACK_CHANNEL = re.compile(r"^[CGD][A-Z0-9]{2,31}$")
# GitHub's own rule for a topic: lowercase letters, digits and hyphens, at most 50.
_TOPIC = re.compile(r"^[a-z0-9][a-z0-9-]{0,49}$")
# What GitHub shows as a check's name: printable, no line breaks.
_CHECK_NAME = re.compile(r"[\w .:/()\[\]-]+")


# -- schedules ----------------------------------------------------------------------------


def next_fire_after(cron: str, timezone: str, after: float) -> int:
    """The next firing strictly after ``after`` (epoch seconds), validating the schedule."""
    check_schedule(cron, timezone)
    return next_firing(cron, timezone, after)


def next_run_of(mission: Mission, after: float) -> int | None:
    """The earliest firing of the mission's schedule triggers, or ``None`` (none, or paused)."""
    if not mission.enabled:
        return None
    fires = [
        next_firing(t.schedule, t.timezone, after)
        for t in mission.triggers
        if t.source == "schedule"
    ]
    return min(fires) if fires else None


# -- validation ----------------------------------------------------------------------------


def _check_trigger(trigger: MissionTrigger) -> None:
    if trigger.source not in TRIGGER_SOURCES:
        raise MissionError(f"Unknown trigger source '{trigger.source}'.")
    if trigger.source == "schedule":
        check_schedule(trigger.schedule, trigger.timezone)
    if trigger.delay_minutes and trigger.source not in DELAYABLE_SOURCES:
        raise MissionError("Only a trigger on an event or a webhook can wait before its run.")
    if not 0 <= trigger.delay_minutes <= MAX_TRIGGER_DELAY_MINUTES:
        raise MissionError(
            f"A trigger waits between 0 and {MAX_TRIGGER_DELAY_MINUTES} minutes (24 hours)."
        )
    _check_topics(trigger)
    _check_trigger_access(trigger)
    _check_live(trigger)


def _check_trigger_set(mission: Mission) -> None:
    if len(mission.triggers) > MAX_TRIGGERS:
        raise MissionError(f"A mission has at most {MAX_TRIGGERS} triggers.")
    _check_one_policy(mission)


def _check_mode(mission: Mission) -> None:
    if mission.mode not in MISSION_MODES:
        raise MissionError(f"Unknown mode '{mission.mode}'.")
    if mission.mode == "review" and not any(t.source in REVIEW_SOURCES for t in mission.triggers):
        raise MissionError("A review mission needs a pull request (merge request) trigger.")


def _check_model_tier(mission: Mission) -> None:
    if mission.model_tier not in MODEL_TIERS:
        raise MissionError(f"Unknown model tier '{mission.model_tier}'.")


def _check_trigger_access(trigger: MissionTrigger) -> None:
    access = trigger.access
    if trigger.source not in CALLED_SOURCES:
        if access != TriggerAccess():
            raise MissionError(
                "Only a trigger that is called (a webhook, a live call) restricts its callers."
            )
        return
    if access.mode not in ACCESS_MODES:
        raise MissionError(f"Unknown access '{access.mode}'.")
    if len(access.ip_ranges) > MAX_IP_RANGES:
        raise MissionError(f"A trigger allows at most {MAX_IP_RANGES} IP ranges.")
    for value in access.ip_ranges:
        try:
            parse_network(value)
        except ValueError as err:
            raise MissionError(
                f"'{value}' is not an IP address or range (203.0.113.7, 10.0.0.0/8)."
            ) from err
    if access.mode != "member" and (access.users or access.teams):
        raise MissionError("Members and teams are allowed only on a trigger members call.")
    if len(access.users) + len(access.teams) > MAX_ACCESS_SUBJECTS:
        raise MissionError(f"A trigger names at most {MAX_ACCESS_SUBJECTS} members and teams.")


def _check_live(trigger: MissionTrigger) -> None:
    options = trigger.live
    if trigger.source != LIVE_SOURCE:
        if options != LiveOptions():
            raise MissionError("Only a live trigger keeps its caller connected.")
        return
    if options.events not in LIVE_EVENTS:
        raise MissionError(f"Unknown events '{options.events}'.")
    for name, (least, most) in LIVE_BOUNDS.items():
        if not least <= getattr(options, name) <= most:
            raise MissionError(f"{name} is between {least} and {most}.")


def _check_one_policy(mission: Mission) -> None:
    """Triggers of one source share an address, so they cannot disagree on who may call it."""
    for source in CALLED_SOURCES:
        if len({t.access for t in mission.triggers if t.source == source}) > 1:
            raise MissionError(f"The mission's {source} triggers must allow the same callers.")
    if sum(t.source == LIVE_SOURCE for t in mission.triggers) > 1:
        raise MissionError("A mission has one live trigger.")


def _check_topics(trigger: MissionTrigger) -> None:
    topics = trigger.filter.topics
    if not topics:
        return
    if not trigger.source.startswith("github_"):
        raise MissionError(
            "Only GitHub tells a repository's topics: a topic filter needs a GitHub trigger."
        )
    wrong = next((t for t in topics if not _TOPIC.match(t)), None)
    if wrong is not None:
        raise MissionError(
            f"'{wrong}' is not a GitHub topic (lowercase letters, digits and hyphens, at most 50)."
        )


def _check_output_schema(schema: dict[str, Any]) -> None:
    if not schema:
        return
    if len(str(schema)) > MAX_OUTPUT_SCHEMA_CHARS:
        raise MissionError(
            f"The output schema is limited to {MAX_OUTPUT_SCHEMA_CHARS:,} characters: the agent "
            "reads it on every step of the run."
        )
    if schema.get("type") != "object":
        raise MissionError('The output schema describes an object (`"type": "object"`).')
    try:
        jsonschema.Draft202012Validator.check_schema(schema)
    except jsonschema.SchemaError as err:
        raise MissionError(f"The output schema is not valid JSON Schema: {err.message}") from err


def _check_delivery(mission: Mission, delivery: Delivery) -> None:
    if delivery.kind not in DELIVERY_KINDS:
        raise MissionError(f"Unknown delivery '{delivery.kind}'.")
    if delivery.kind == "chat" and not _SLACK_CHANNEL.match(delivery.channel):
        raise MissionError("A chat delivery names a Slack channel id (C..., G... or D...).")
    if delivery.kind == "webhook":
        if not delivery.url.startswith("https://"):
            raise MissionError("A webhook delivery sends to an https URL.")
    if delivery.kind in SHAPED_DELIVERIES:
        _check_output_schema(delivery.output_schema)
    if delivery.kind == "caller" and not any(t.source in REQUEST_SOURCES for t in mission.triggers):
        raise MissionError(
            "A result goes back to the caller of a run: the mission needs a webhook, live or Run "
            "now trigger."
        )
    if delivery.kind in ITEM_DELIVERIES and not any(
        t.source in ITEM_SOURCES for t in mission.triggers
    ):
        raise MissionError(
            "A review or comment is posted on the pull request or issue the event is about: the "
            "mission needs a trigger on one."
        )
    if delivery.kind == "github_review" and not any(
        t.source in REVIEW_SOURCES for t in mission.triggers
    ):
        raise MissionError("A review needs a pull request (merge request) trigger.")
    if delivery.kind == "pull_request" and mission.mode != "work":
        raise MissionError("A review mission changes no code, so it opens no pull request.")
    if delivery.kind == "github_check":
        _check_check(mission, delivery)


def _check_check(mission: Mission, delivery: Delivery) -> None:
    if not may_report_check(mission):
        raise MissionError(
            "A check can be required to merge: only a team's or the organization's mission "
            "reports one. Change the owner, or drop the check."
        )
    if not any(t.source == "github_pr" for t in mission.triggers):
        raise MissionError(
            "A check is reported on a pull request's commit: it needs a GitHub pull request trigger."
        )
    if delivery.optional:
        raise MissionError(
            "A check always reports (failure when the run has no verdict): it cannot be optional."
        )
    name = delivery.check_name
    if name and (len(name) > MAX_CHECK_NAME_CHARS or not _CHECK_NAME.fullmatch(name)):
        raise MissionError(
            f"A check's name is at most {MAX_CHECK_NAME_CHARS} characters: letters, digits, "
            "spaces and . : / ( ) [ ] _ -."
        )


def _check_pre_checks(mission: Mission) -> None:
    if not mission.pre_checks:
        return
    if len(mission.pre_checks) > MAX_PRE_CHECKS:
        raise MissionError(f"A mission runs at most {MAX_PRE_CHECKS} pre-checks.")
    if not any(t.source == "github_pr" for t in mission.triggers):
        raise MissionError(
            "Pre-checks run on a pull request: they need a GitHub pull request trigger."
        )
    names = [check.name for check in mission.pre_checks]
    if len(set(names)) != len(names):
        raise MissionError("Each pre-check has a name of its own.")
    for check in mission.pre_checks:
        if not check.name or len(check.name) > MAX_PRE_CHECK_NAME_CHARS:
            raise MissionError(
                f"A pre-check has a name of 1 to {MAX_PRE_CHECK_NAME_CHARS} characters."
            )
        if not check.command.strip() or len(check.command) > MAX_PRE_CHECK_COMMAND_CHARS:
            raise MissionError(
                f"A pre-check runs a command of 1 to {MAX_PRE_CHECK_COMMAND_CHARS:,} characters."
            )


def _check_repositories(mission: Mission) -> None:
    if len(mission.git_repos) > MAX_REPOSITORIES:
        raise MissionError(f"A mission names at most {MAX_REPOSITORIES} repositories.")


def _check_writes(mission: Mission) -> None:
    if mission.github_write:
        return
    if any(d.kind == "pull_request" for d in mission.deliveries):
        raise MissionError("Opening a pull request needs GitHub writes: allow them.")
    if mission.auto_fix:
        raise MissionError("Following up a pull request pushes fixes: allow GitHub writes.")


def _check_caller_servers(mission: Mission) -> None:
    ids = [server.server_id for server in mission.caller_servers]
    if not ids:
        return
    if len(ids) > MAX_CALLER_SERVERS or len(set(ids)) != len(ids):
        raise MissionError(f"At most {MAX_CALLER_SERVERS} servers take their caller's credentials.")
    if any(t.source not in REQUEST_SOURCES for t in mission.triggers):
        raise MissionError(
            "Nobody provides credentials when a schedule or an event starts the run: such a "
            "mission is only started by a webhook, a live call or Run now."
        )


def _check_name(mission: Mission) -> None:
    if not mission.name:
        raise MissionError("A mission needs a name.")


def _check_instructions(mission: Mission) -> None:
    if len(mission.instructions) > MAX_INSTRUCTIONS_CHARS:
        raise MissionError(f"Instructions are limited to {MAX_INSTRUCTIONS_CHARS:,} characters.")


def _check_delivery_set(mission: Mission) -> None:
    kinds = [d.kind for d in mission.deliveries]
    if len(kinds) > MAX_DELIVERIES or len(set(kinds)) != len(kinds):
        raise MissionError(f"At most {MAX_DELIVERIES} deliveries, one of each kind.")


def _checks(mission: Mission) -> Iterator[tuple[str, Callable[[], None]]]:
    """Every check of a mission, with the field it is about, in the order they are reported."""
    yield "name", partial(_check_name, mission)
    yield "instructions", partial(_check_instructions, mission)
    yield "triggers", partial(_check_trigger_set, mission)
    for index, trigger in enumerate(mission.triggers):
        yield f"triggers.{index}", partial(_check_trigger, trigger)
    yield "mode", partial(_check_mode, mission)
    yield "model_tier", partial(_check_model_tier, mission)
    yield "deliveries", partial(_check_delivery_set, mission)
    for index, delivery in enumerate(mission.deliveries):
        yield f"deliveries.{index}", partial(_check_delivery, mission, delivery)
    yield "git_repos", partial(_check_repositories, mission)
    yield "github_write", partial(_check_writes, mission)
    yield "pre_checks", partial(_check_pre_checks, mission)
    yield "caller_servers", partial(_check_caller_servers, mission)


def _tidied(mission: Mission) -> Mission:
    return replace(
        mission,
        name=" ".join(mission.name.split())[:120],
        git_repos=tuple(dict.fromkeys(r for r in mission.git_repos if r)),
        pre_checks=tuple(
            PreCheck(" ".join(check.name.split()), check.command.strip())
            for check in mission.pre_checks
        ),
        full_review=mission.full_review and mission.mode == "review",
    )


def problems(mission: Mission) -> list[MissionError]:
    """Everything wrong with the mission, one error per field."""
    found: list[MissionError] = []
    for field, check in _checks(_tidied(mission)):
        try:
            check()
        except MissionError as err:
            err.field = field
            found.append(err)
    return found


def validate(mission: Mission) -> Mission:
    """The mission as stored, or ``MissionError`` naming the first thing that is wrong."""
    if wrong := problems(mission):
        raise wrong[0]
    mission = _tidied(mission)
    if any(d.kind == "session" for d in mission.deliveries):
        return mission
    return replace(mission, deliveries=(Delivery("session"), *mission.deliveries))


async def check_webhook_urls(mission: Mission) -> None:
    """A webhook delivery's URL must resolve to public addresses (pinned again at each send)."""
    for delivery in mission.deliveries:
        if delivery.kind != "webhook":
            continue
        try:
            await resolve_public_target(delivery.url)
        except UnsafeURLError as err:
            raise MissionError(f"Webhook URL refused: {err}") from err


# -- rows -----------------------------------------------------------------------------------


def _trigger(raw: dict[str, Any]) -> MissionTrigger:
    rules = raw.get("filter") if isinstance(raw.get("filter"), dict) else {}
    return MissionTrigger(
        source=str(raw.get("source") or ""),
        filter=TriggerFilter(
            **{
                key: tuple(str(v) for v in (rules or {}).get(key) or ())
                for key in TriggerFilter.__dataclass_fields__
            }
        ),
        schedule=str(raw.get("schedule") or ""),
        timezone=str(raw.get("timezone") or "UTC"),
        delay_minutes=_minutes(raw.get("delay_minutes")),
        access=_access(raw.get("access")),
        live=_live(raw.get("live")),
    )


def _live(raw: Any) -> LiveOptions:
    if not isinstance(raw, dict):
        return LiveOptions()
    known = {k: v for k, v in raw.items() if k in LiveOptions.__dataclass_fields__}
    return LiveOptions(**known)


def _access(raw: Any) -> TriggerAccess:
    """A trigger saved before access policies is a signed one, as it was."""
    if not isinstance(raw, dict):
        return TriggerAccess()
    mode = str(raw.get("mode") or "signature")
    return TriggerAccess(
        # An unknown mode must not open the trigger: it falls back to the one that needs a secret.
        mode=next((m for m in ACCESS_MODES if m == mode), "signature"),
        ip_ranges=tuple(str(v) for v in raw.get("ip_ranges") or ()),
        users=tuple(str(v) for v in raw.get("users") or ()),
        teams=tuple(str(v) for v in raw.get("teams") or ()),
    )


def _minutes(raw: Any) -> int:
    try:
        return int(raw or 0)
    except (TypeError, ValueError):
        return 0


def _delivery(raw: dict[str, Any]) -> Delivery:
    kind = str(raw.get("kind") or "session")
    return Delivery(
        kind=next((k for k in DELIVERY_KINDS if k == kind), "session"),
        bot_id=str(raw.get("bot_id") or ""),
        channel=str(raw.get("channel") or ""),
        url=str(raw.get("url") or ""),
        output_schema=dict(raw.get("output_schema") or {}),
        optional=bool(raw.get("optional")),
        check_name=str(raw.get("check_name") or ""),
    )


def _pre_checks(raw: Any) -> tuple[PreCheck, ...]:
    if not isinstance(raw, list):
        return ()
    return tuple(
        PreCheck(str(c.get("name") or ""), str(c.get("command") or ""))
        for c in raw
        if isinstance(c, dict)
    )


def triggers_json(mission: Mission) -> list[dict[str, Any]]:
    return [
        {**asdict(t), "filter": {k: list(v) for k, v in asdict(t.filter).items()}}
        for t in mission.triggers
    ]


def deliveries_json(mission: Mission) -> list[dict[str, Any]]:
    return [
        {k: v for k, v in asdict(d).items() if v not in ("", {}, None, False)}
        for d in mission.deliveries
    ]


_SCALARS = (
    "id", "org_id", "scope", "user_id", "team_id", "name", "instructions", "agent_id",
    "permission_mode", "model_tier", "sandbox_type", "network_access", "mode", "auto_fix",
    "git_branch",
    "full_review", "github_write", "enabled", "run_as", "follows_deployment",
    "webhook_fingerprint", "next_run_at",
    "last_run_at", "last_session_id", "last_status", "created_by", "created_at", "updated_at",
)  # fmt: skip


def _bindings(raw: Any) -> tuple[SlackBinding, ...]:
    if not isinstance(raw, list):
        return ()
    return tuple(b for b in map(_binding, raw) if b is not None)


def _binding(raw: Any) -> SlackBinding | None:
    if not isinstance(raw, dict) or not raw.get("channel") or not raw.get("bot_id"):
        return None
    return SlackBinding(
        channel=str(raw["channel"]),
        bot_id=str(raw["bot_id"]),
        team_id=str(raw.get("team_id") or ""),
        name=str(raw.get("name") or ""),
        private=bool(raw.get("private")),
        bound_by=str(raw.get("bound_by") or ""),
        bound_at=int(raw.get("bound_at") or 0),
    )


def from_row(row: MissionModel | dict[str, Any]) -> Mission:
    def field(name: str) -> Any:
        return row.get(name) if isinstance(row, dict) else getattr(row, name, None)

    return Mission(
        **{name: field(name) for name in _SCALARS},
        triggers=tuple(_trigger(t) for t in field("triggers") or [] if isinstance(t, dict)),
        deliveries=tuple(_delivery(d) for d in field("deliveries") or [] if isinstance(d, dict)),
        git_repos=tuple(str(r) for r in field("git_repos") or [] if r),
        pre_checks=_pre_checks(field("pre_checks")),
        slack_bindings=_bindings(field("slack_bindings")),
        caller_servers=tuple(
            CallerServer(str(s.get("server_id") or ""), bool(s.get("required", True)))
            for s in field("caller_servers") or []
            if isinstance(s, dict)
        ),
    )


def _columns(mission: Mission) -> dict[str, Any]:
    # ``slack_bindings`` is not a column a save writes: only ``change_bindings`` changes it, so
    # saving a mission from the cockpit can neither add a binding nor drop one made meanwhile.
    return {
        **{name: getattr(mission, name) for name in _SCALARS},
        "triggers": triggers_json(mission),
        "deliveries": deliveries_json(mission),
        "git_repos": list(mission.git_repos),
        "pre_checks": [asdict(check) for check in mission.pre_checks],
        "caller_servers": [asdict(server) for server in mission.caller_servers],
    }


# What a person edits. The rest of a row belongs to the platform (the schedule's claim, the last run,
# the service member, the bound channels) and is only ever written by itself, under the row's lock.
OWNER_FIELDS = frozenset({"scope", "user_id", "team_id"})
EDITABLE_FIELDS = OWNER_FIELDS | {
    "name", "instructions", "triggers", "deliveries", "agent_id", "permission_mode", "model_tier",
    "sandbox_type", "network_access", "mode", "auto_fix", "git_repos", "git_branch", "full_review",
    "github_write", "pre_checks", "caller_servers", "enabled",
}  # fmt: skip

Secrets = dict[str, str]


# -- the store -------------------------------------------------------------------------------


class MissionStore:
    """Missions in PostgreSQL (tenant-scoped); a process-local dict without a database.

    ``secrets`` (the inbound webhook's and a webhook delivery's, sealed) are kept beside the
    mission and never leave through ``Mission``."""

    def __init__(self, db_manager: DatabaseSessionManager | None) -> None:
        self.bound_to = db_manager
        self._memory: dict[str, tuple[Mission, dict[str, str]]] = {}

    @property
    def _db(self) -> DatabaseSessionManager | None:
        # Decided at each call, like the request-scoped stores: the store lives as long as the
        # app, and a manager that was closed since has no session factory any more.
        manager = self.bound_to
        return (
            manager if manager is not None and getattr(manager, "session_factory", None) else None
        )

    async def _all(self, org_id: str) -> list[Mission]:
        if self._db is None:
            return [m for m, _ in self._memory.values() if m.org_id == org_id]
        async with self._db.session(tenant_org_id=org_id) as session:
            rows = await session.execute(select(MissionModel).where(MissionModel.org_id == org_id))
            return [from_row(row) for row in rows.scalars()]

    async def all_for(self, org_id: str, viewer: Viewer | None = None) -> list[Mission]:
        """The organization's missions (``viewer``: only those they may see), oldest first."""
        found = await self._all(org_id)
        if viewer is not None:
            found = [m for m in found if can_see(viewer, owner_of(m))]
        return sorted(found, key=lambda m: m.created_at)

    async def get(self, org_id: str, mission_id: str) -> Mission | None:
        if self._db is None:
            held = self._memory.get(mission_id)
            return held[0] if held and held[0].org_id == org_id else None
        async with self._db.session(tenant_org_id=org_id) as session:
            row = await session.get(MissionModel, mission_id)
            return from_row(row) if row is not None and row.org_id == org_id else None

    async def secrets(self, org_id: str, mission_id: str) -> dict[str, str]:
        if self._db is None:
            held = self._memory.get(mission_id)
            return dict(held[1]) if held and held[0].org_id == org_id else {}
        async with self._db.session(tenant_org_id=org_id) as session:
            row = await session.get(MissionModel, mission_id)
            return dict(row.secrets or {}) if row is not None and row.org_id == org_id else {}

    async def _enforce_caps(self, mission: Mission) -> None:
        missions = await self._all(mission.org_id)
        if len(missions) >= MAX_MISSIONS_PER_ORG:
            raise MissionError("This organization has reached its mission limit.")
        mine = [m for m in missions if m.scope == "user" and m.user_id == mission.user_id]
        if mission.scope == "user" and len(mine) >= MAX_MISSIONS_PER_USER:
            raise MissionError("You have reached your mission limit.")

    async def create(self, mission: Mission, secrets: dict[str, str]) -> Mission:
        now = int(time.time())
        mission = validate(
            replace(
                mission,
                id=f"mission_{uuid.uuid4().hex[:10]}",
                created_at=now,
                updated_at=now,
                slack_bindings=(),
            )
        )
        mission.next_run_at = next_run_of(mission, now)
        await self._enforce_caps(mission)
        if self._db is None:
            self._memory[mission.id] = (mission, dict(secrets))
            _note_team(mission, 1)
            return mission
        async with self._db.session(tenant_org_id=mission.org_id) as session:
            session.add(MissionModel(**_columns(mission), secrets=dict(secrets)))
        return mission

    async def create_built_in(self, mission: Mission) -> Mission:
        """The organization's built-in mission, stored unless it is already."""
        now = int(time.time())
        mission = replace(mission, created_at=now, updated_at=now)
        if self._db is None:
            return self._memory.setdefault(mission.id, (mission, {}))[0]
        org = OrganizationModel
        async with self._db.session(tenant_org_id=mission.org_id) as session:
            stored = await session.get(MissionModel, mission.id)
            if stored is None:
                # The organization of a deployment that maps no installation may not exist yet.
                await session.execute(
                    insert(org)
                    .values(
                        id=mission.org_id,
                        name=mission.org_id,
                        slug=mission.org_id.replace("_", "-"),
                    )
                    .on_conflict_do_nothing()
                )
                await session.execute(
                    insert(MissionModel)
                    .values(**_columns(mission), secrets={})
                    .on_conflict_do_nothing(index_elements=["id"])
                )
                stored = await session.get(MissionModel, mission.id)
        return from_row(stored) if stored is not None else mission

    async def _change(
        self,
        org_id: str,
        mission_id: str,
        columns: Collection[str],
        change: Callable[[Mission, Secrets], tuple[Mission, Secrets]],
    ) -> Mission | None:
        """Write ``columns`` of what ``change`` makes of the mission as it is now, under its row's
        lock: what another writer changed meanwhile is neither lost nor brought back."""
        if self._db is None:
            held = self._memory.get(mission_id)
            if held is None or held[0].org_id != org_id:
                return None
            changed, secrets = change(held[0], dict(held[1]))
            self._memory[mission_id] = (changed, secrets)
            _note_team(held[0], -1)
            _note_team(changed, 1)
            return changed
        async with self._db.session(tenant_org_id=org_id) as session:
            row = await session.get(MissionModel, mission_id, with_for_update=True)
            if row is None or row.org_id != org_id:
                return None
            changed, secrets = change(from_row(row), dict(row.secrets or {}))
            values = {
                **_columns(changed),
                "secrets": secrets,
                "slack_bindings": [asdict(b) for b in changed.slack_bindings],
            }
            for column in columns:
                setattr(row, column, values[column])
        return changed

    async def save(
        self,
        mission: Mission,
        secrets: Secrets | Callable[[Mission, Secrets], Secrets] | None = None,
        only: Collection[str] = EDITABLE_FIELDS,
    ) -> Mission:
        """Save a person's edit: the ``only`` fields of ``mission``. ``secrets`` replaces the
        stored ones, or says what they become (``None`` keeps them)."""

        def edit(held: Mission, kept: Secrets) -> tuple[Mission, Secrets]:
            edited = replace(
                held, **{f: getattr(mission, f) for f in only}, updated_at=int(time.time())
            )
            # A shared mission's service member is its own; one that changed hands runs as another.
            if owner_of(edited) != owner_of(held) or not held.run_as:
                edited = replace(edited, run_as=mission.run_as)
            edited = validate(edited)
            if edited.triggers != held.triggers:
                edited = replace(edited, follows_deployment=False)
            if _schedule_changed(held, edited):
                edited = replace(edited, next_run_at=next_run_of(edited, time.time()))
            if callable(secrets):
                return edited, secrets(edited, kept)
            return edited, kept if secrets is None else dict(secrets)

        columns = {
            *only, "updated_at", "run_as", "deliveries", "next_run_at", "secrets",
            "follows_deployment",
        }  # fmt: skip
        saved = await self._change(mission.org_id, mission.id, columns, edit)
        if saved is None:
            raise MissionError("The mission was deleted meanwhile.")
        return saved

    async def follow_deployment(
        self, org_id: str, mission_id: str, change: Callable[[Mission], Mission]
    ) -> Mission | None:
        """Apply the deployment's ``change`` to its built-in mission's triggers and name, unless
        someone has changed those triggers, even just now."""

        def follow(held: Mission, secrets: Secrets) -> tuple[Mission, Secrets]:
            return change(held) if held.follows_deployment else held, secrets

        return await self._change(org_id, mission_id, ("triggers", "name"), follow)

    async def switch(self, org_id: str, mission_id: str, enabled: bool) -> Mission | None:
        """Switch the mission on or off. Off works whatever else is wrong with it: nothing is
        validated, and nothing else is written."""

        def turn(held: Mission, secrets: Secrets) -> tuple[Mission, Secrets]:
            changed = replace(held, enabled=enabled, updated_at=int(time.time()))
            if enabled:
                changed = validate(changed)
            if not enabled or not held.enabled:
                changed = replace(changed, next_run_at=next_run_of(changed, time.time()))
            return changed, secrets

        columns = ("enabled", "next_run_at", "updated_at")
        return await self._change(org_id, mission_id, columns, turn)

    async def block(self, org_id: str, mission_id: str, status: str) -> None:
        """Switch the mission off and say why where its latest run's status shows."""

        values: dict[str, Any] = {"enabled": False, "next_run_at": None, "last_status": status}
        if self._db is None:
            held = self._memory.get(mission_id)
            if held is not None and held[0].org_id == org_id:
                self._memory[mission_id] = (replace(held[0], **values), held[1])
            return
        async with self._db.session(tenant_org_id=org_id) as session:
            await session.execute(
                update(MissionModel)
                .where(MissionModel.id == mission_id, MissionModel.org_id == org_id)
                .values(**values)
            )

    async def note_status(self, org_id: str, mission_id: str, session_id: str, status: str) -> None:
        """What the latest run, in ``session_id``, has come to since it ended."""
        if self._db is None:
            held = self._memory.get(mission_id)
            if held is not None and held[0].last_session_id == session_id:
                self._memory[mission_id] = (replace(held[0], last_status=status), held[1])
            return
        async with self._db.session(tenant_org_id=org_id) as session:
            await session.execute(
                update(MissionModel)
                .where(MissionModel.id == mission_id, MissionModel.last_session_id == session_id)
                .values(last_status=status)
            )

    async def set_secret(self, org_id: str, mission_id: str, which: str, stored: str) -> bool:
        """Replace one of the mission's secrets; ``False`` when it has none by that name."""
        found = False

        def rotate(held: Mission, secrets: Secrets) -> tuple[Mission, Secrets]:
            nonlocal found
            found = which in secrets
            return held, {**secrets, which: stored} if found else secrets

        await self._change(org_id, mission_id, ("secrets",), rotate)
        return found

    async def set_run_as(self, org_id: str, mission_id: str, member: str) -> None:
        """The member a shared mission runs as, made at its first run."""
        await self._change(
            org_id, mission_id, ("run_as",), lambda m, kept: (replace(m, run_as=member), kept)
        )

    async def change_bindings(
        self,
        org_id: str,
        mission_id: str,
        change: Callable[[tuple[SlackBinding, ...]], tuple[SlackBinding, ...]],
    ) -> Mission | None:
        """Apply ``change`` to the mission's bound Slack channels."""

        def bind(held: Mission, secrets: Secrets) -> tuple[Mission, Secrets]:
            return replace(held, slack_bindings=change(held.slack_bindings)), secrets

        return await self._change(org_id, mission_id, ("slack_bindings",), bind)

    async def mark_run(
        self, org_id: str, mission_id: str, session_id: str | None, status: str
    ) -> None:
        """Remember the latest run (and its session) so the page can link to it."""
        now = int(time.time())
        if self._db is None:
            held = self._memory.get(mission_id)
            if held is not None:
                ran = replace(
                    held[0], last_run_at=now, last_session_id=session_id, last_status=status
                )
                self._memory[mission_id] = (ran, held[1])
            return
        async with self._db.session(tenant_org_id=org_id) as session:
            await session.execute(
                update(MissionModel)
                .where(MissionModel.id == mission_id)
                .values(last_run_at=now, last_session_id=session_id, last_status=status)
            )

    async def delete(self, org_id: str, mission_id: str) -> bool:
        """Delete the mission with its runs, unless one still works or waits: ``False`` then, and
        when there is no such mission. ``mission_control.delete_mission`` ends them first."""
        if self._db is None:
            held = self._memory.get(mission_id)
            if held is None or held[0].org_id != org_id:
                return False
            del self._memory[mission_id]
            _note_team(held[0], -1)
            return True
        async with self._db.session(tenant_org_id=org_id) as session:
            # The lock a run is admitted under: none starts while this looks.
            row = await session.get(MissionModel, mission_id, with_for_update=True)
            if row is None or row.org_id != org_id:
                return False
            works = select(MissionRunModel.id).where(
                MissionRunModel.mission_id == mission_id,
                MissionRunModel.status.in_(OPEN_RUN_STATUSES),
            )
            if await session.scalar(works.limit(1)) is not None:
                return False
            await session.delete(row)
        return True

    async def claim_due(self, admin_db: Any, now: float | None = None) -> list[Mission]:
        """Missions whose schedule has come. Each firing is taken by moving ``next_run_at`` and, in
        the same transaction, storing the run it owes among the waiting ones, so no failure in
        between loses it. Runs on the schema-owner connection (it must see every tenant); a
        replica skips the rows another holds, or a person is saving."""
        moment = now if now is not None else time.time()
        if admin_db is None:
            return self._claim_in_memory(moment)
        claimed: list[Mission] = []
        async with admin_db.session() as session:
            due = await session.execute(
                select(MissionModel)
                .where(MissionModel.enabled.is_(True), MissionModel.next_run_at <= int(moment))
                .with_for_update(skip_locked=True)
            )
            for row in due.scalars().all():
                mission = from_row(row)
                row.next_run_at, fires = _after_firing(mission, moment)
                if fires:
                    waiting = row_of(scheduled_run(mission, int(moment)))
                    session.add(MissionDelayedRunModel(**waiting))
                    claimed.append(mission)
        return claimed

    def _claim_in_memory(self, moment: float) -> list[Mission]:
        claimed: list[Mission] = []
        for mission_id, (mission, secrets) in list(self._memory.items()):
            if mission.enabled and mission.next_run_at and mission.next_run_at <= moment:
                following, fires = _after_firing(mission, moment)
                self._memory[mission_id] = (replace(mission, next_run_at=following), secrets)
                if fires:
                    run = scheduled_run(mission, int(moment))
                    DelayedRunStore._MEMORY[run.id] = run
                    claimed.append(mission)
        return claimed

    async def matching(self, org_id: str, event: TriggerEvent) -> list[Mission]:
        """The organization's enabled missions with a trigger that takes ``event``."""
        return [
            m
            for m in await self._all(org_id)
            if m.enabled and any(matches(t, event) for t in m.triggers)
        ]


# A stored schedule that cannot be read any more (a time zone that went) is looked at again then.
UNREADABLE_SCHEDULE_SECONDS = 24 * 3600


def _after_firing(mission: Mission, moment: float) -> tuple[int | None, bool]:
    """(the firing after this one, whether this one runs). A mission is never switched off here:
    only a person does that."""
    try:
        return next_run_of(mission, moment), True
    except MissionError as err:
        logger.warning("The schedule of mission %s cannot be followed: %s", mission.id, err)
        return int(moment) + UNREADABLE_SCHEDULE_SECONDS, False


def _schedule_changed(before: Mission, after: Mission) -> bool:
    def schedule(m: Mission) -> list[tuple[str, str]]:
        return sorted((t.schedule, t.timezone) for t in m.triggers if t.source == "schedule")

    return schedule(before) != schedule(after) or before.enabled != after.enabled


def _note_team(mission: Mission, delta: int) -> None:
    if mission.team_id:
        note_memory_owned(mission.org_id, mission.team_id, "missions", delta)


def service_member_id(mission_id: str) -> str:
    """The member a shared mission runs as: stable, and never a person's id."""
    digest = hashlib.sha256(mission_id.encode()).hexdigest()[:16]
    return f"{SERVICE_MEMBER_PREFIX}{digest}"


def is_service_member(user_id: str) -> bool:
    return user_id.startswith(SERVICE_MEMBER_PREFIX)
