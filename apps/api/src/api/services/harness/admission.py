"""Whether a harness turn may run, before anything starts.

The rules the platform enforces for external harnesses (the responsibility for how a member
uses their own plan stays theirs):

* neither the organization nor the operator blocked the harness, and the organization allows
  the host;
* a subscription runs in a sandbox only where the operator allows it, and only in a session no
  one else can use: another person could not read the token, but could spend the member's plan;
* one member runs at most ``harness.max_concurrent_turns_per_member`` harness turns at once;
* a credential may pay for the turn (``credentials.py``).

A refused turn ends with an ``error_kind`` the cockpit turns into the right card, unless the
agent falls back to the native loop.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Sequence
from dataclasses import replace
from typing import Any

from llm_gateway.model_policy import model_refusal
from sqlalchemy import select

from api.db.models import SessionModel
from api.services.agent_sessions import PRIVATE_MARKERS
from api.services.harness.catalogue import governed_id, resolve_alias
from api.services.harness.runner_host import runner_host_for
from api.services.harness.runners import online_runner
from api.services.mission_records import MISSION_ID_KEY
from api.services.model_rules import model_rules
from api.services.settings import effective_settings
from specifications.interfaces.harness import (
    HARNESS_TITLES,
    HarnessSpec,
    HarnessUnavailableError,
)
from specifications.interfaces.session import SessionRecord, SessionSource, shared_teams_of

logger = logging.getLogger(__name__)

# Session metadata a running harness turn carries, so every replica can count a member's turns.
RUNNING_KEY = "harness_running"


def _listed(value: Any) -> set[str]:
    if isinstance(value, str):
        return {part.strip() for part in value.split(",") if part.strip()}
    if isinstance(value, Sequence):
        return {str(part).strip() for part in value if str(part).strip()}
    return set()


async def harness_setup_problem(db_mgr: Any, org_id: str, kind: str, host: str) -> str | None:
    """Why the organization cannot run ``kind`` on ``host`` now, or ``None``."""
    settings = await effective_settings(db_mgr, org_id, "harness")
    title = HARNESS_TITLES.get(kind, kind)
    if kind in _listed(settings.get("disabled_kinds")):
        return f"{title} is switched off on this deployment."
    if kind in _listed(settings.get("blocked_kinds")):
        return (
            f"{title} is blocked in this organization (Settings > Models & keys > External "
            "harnesses)."
        )
    hosts = _listed(settings.get("hosts"))
    wanted = {"sandbox": {"sandbox"}, "runner": {"runner"}}.get(host, {"sandbox", "runner"})
    if not hosts & wanted:
        return f"{title} may not run on that host in this organization."
    return None


def is_private(session: SessionRecord) -> bool:
    """Whether only its owner can use the session: not shared, no collaborators or teams, and
    not a shared Slack thread."""
    if session.is_shared or session.collaborators or shared_teams_of(session.metadata):
        return False
    if session.source == SessionSource.SLACK:
        metadata = session.metadata or {}
        return any(metadata.get(marker) for marker in PRIVATE_MARKERS)
    return True


async def running_harness_turns(db_mgr: Any, org_id: str, requester: str, exclude: str) -> int:
    """The member's harness turns running now, on every replica."""
    if db_mgr is None:
        return 0
    async with db_mgr.session(tenant_org_id=org_id) as session:
        rows = await session.execute(
            select(SessionModel.id, SessionModel.metadata_json).where(
                SessionModel.org_id == org_id, SessionModel.is_processing.is_(True)
            )
        )
        return sum(
            1
            for session_id, metadata in rows.all()
            if session_id != exclude
            and isinstance(metadata, dict)
            and isinstance(metadata.get(RUNNING_KEY), dict)
            and metadata[RUNNING_KEY].get("requester") == requester
        )


def mission_harness_problem(spec: HarnessSpec, scope: str) -> str | None:
    """Why missions of ``scope`` cannot run on ``spec``, or ``None``.

    A mission runs unattended in the session's sandbox: never on a member's runner, which may be
    asleep when the schedule fires and is not the platform's to drive; and a subscription pays
    only for its owner's own requests, so only for their personal missions.
    """
    title = HARNESS_TITLES.get(spec.kind, spec.kind)
    if spec.host == "runner":
        return (
            f"Missions run only in a sandbox, and this agent runs {title} on the requester's "
            "runner: set its runtime to the sandbox (or to the runner when it is online, else "
            "the sandbox)."
        )
    if spec.kind == "codex" and spec.auth != "api_key":
        return (
            "A Codex subscription runs only on a member's runner, and missions run in a sandbox: "
            "use an agent that pays for Codex with an API key."
        )
    if scope != "user" and spec.auth == "subscription":
        return (
            f"A {title} subscription pays only for its owner's own requests: a team's or the "
            "organization's mission needs an agent that pays with an API key."
        )
    return None


def is_mission_session(session: SessionRecord) -> bool:
    return bool((session.metadata or {}).get(MISSION_ID_KEY))


def for_mission(spec: HarnessSpec, session: SessionRecord) -> HarnessSpec:
    """The spec a mission run uses: in the sandbox, never on a runner."""
    if not is_mission_session(session):
        return spec
    scope = "user" if is_private(session) else "shared"
    if problem := mission_harness_problem(spec, scope):
        raise HarnessUnavailableError("harness_unavailable", problem)
    return replace(spec, host="sandbox") if spec.host != "sandbox" else spec


async def choose_host(db_mgr: Any, org_id: str, requester: str, spec: HarnessSpec) -> HarnessSpec:
    """The host this turn runs on: the member's runner when it is online and wanted."""
    if spec.host == "sandbox":
        return spec
    if await runner_host_for(db_mgr, org_id, requester) is not None:
        return replace(spec, host="runner")
    if spec.host == "runner_then_sandbox":
        return replace(spec, host="sandbox")
    state = "offline: start it on your machine"
    if await online_runner(db_mgr, org_id, requester) is not None:
        state = "connected to another server of this deployment: restart it to try again"
    raise HarnessUnavailableError(
        "harness_unavailable",
        f"Your runner is {state} (Settings > Subscriptions & runners). "
        "Your messages run on your own runner only, never on another member's.",
    )


async def check(
    db_mgr: Any, session: SessionRecord, requester: str, spec: HarnessSpec
) -> HarnessSpec:
    """The spec to run with (its host chosen), or ``HarnessUnavailableError``."""
    org_id = session.tenant_org_id
    problem = await harness_setup_problem(db_mgr, org_id, spec.kind, spec.host)
    if problem is not None:
        raise HarnessUnavailableError("harness_unavailable", problem)
    # The CLI talks to its vendor itself: the organization's model rules are applied here.
    model = governed_id(spec.kind, resolve_alias(spec.kind, spec.model))
    if reason := model_refusal(model, await model_rules(db_mgr, org_id)):
        title = HARNESS_TITLES.get(spec.kind, spec.kind)
        raise HarnessUnavailableError("model_not_allowed", f"{title} cannot run: {reason}")
    spec = await choose_host(db_mgr, org_id, requester, for_mission(spec, session))
    settings = await effective_settings(db_mgr, org_id, "harness", requester)
    if spec.host == "sandbox" and spec.auth != "api_key":
        if not settings.get("subscriptions_in_sandboxes"):
            if spec.auth == "subscription":
                raise HarnessUnavailableError(
                    "harness_auth",
                    "Subscriptions run only on your own runner on this deployment; use a runner "
                    "or an API key.",
                )
            spec = replace(spec, auth="api_key")
        elif not is_private(session):
            raise HarnessUnavailableError(
                "harness_auth",
                "A subscription runs only in a session that only you use: this one is shared. "
                "Start a private session, or use an agent that pays with an API key.",
            )
    limit = int(settings.get("max_concurrent_turns_per_member") or 2)
    if await running_harness_turns(db_mgr, org_id, requester, session.session_id) >= limit:
        raise HarnessUnavailableError(
            "harness_limit",
            f"You already have {limit} harness turns running; wait for one to finish.",
        )
    return spec


def running_marker(requester: str, spec: HarnessSpec) -> dict[str, Any]:
    return {"requester": requester, "kind": spec.kind, "host": spec.host, "since": int(time.time())}


async def admit(
    db_mgr: Any, session: SessionRecord, requester: str, spec: HarnessSpec
) -> HarnessSpec | None:
    """The spec the turn runs with; ``None`` when the agent falls back to the native loop."""
    try:
        return await check(db_mgr, session, requester, spec)
    except HarnessUnavailableError as err:
        if spec.fallback != "native":
            raise
        logger.info(
            "Harness %s unavailable for %s (%s); running the native loop", spec.kind, requester, err
        )
        return None
