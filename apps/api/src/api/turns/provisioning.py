"""Bringing a session's sandbox up (always blank) and running a cloned repository's setup."""

import logging
from collections.abc import Callable, Sequence
from dataclasses import replace
from typing import Any

from config_engine.sandbox_images import HARNESS_TOOLS_IMAGE
from sandbox_driver.exceptions import SandboxError

from api.services.attachments import AttachmentService
from api.services.audit import EgressPolicy
from api.services.git_credentials import (
    inject_git_credentials_into_sandbox,
    resolve_session_git_credentials,
)
from api.services.git_gateway_env import gateway_endpoint, github_api_url_of
from api.services.repo_setup import find_setup_plan, run_setup
from api.services.sandbox_catalogue import SandboxCatalogue, SandboxEntry
from api.services.sandbox_network import (
    APPLIED_NETWORK_KEY,
    APPLIED_SPECIFICATION_KEY,
    network_fingerprint,
    session_allowlist,
    specification_fingerprint,
)
from api.services.sandbox_quota import enforce_running_sandbox_quota
from api.services.session_env import APPLIED_TYPE_KEY
from api.services.session_files import materialise_session_files, turn_session_file_store
from api.services.session_support import _repo_slug
from api.services.settings import (
    effective_settings,
    load_org_config,
)
from api.services.skills_lookup import _find_visible_skill
from api.services.slash_commands import expand_skill, parse_slash_command
from api.services.teams import turn_teams
from api.turns.working_memory import restore_working_memory
from specifications.interfaces.agent import AgentBinding, ModelAttribution, TurnPolicy
from specifications.interfaces.events import EventBusProtocol, EventType, SessionEvent
from specifications.interfaces.sandbox import (
    ResourceLimits,
    SandboxDriverProtocol,
    SandboxStatus,
    WorkspaceSpec,
)
from specifications.interfaces.session import (
    SessionRecord,
    SessionStoreProtocol,
)

logger = logging.getLogger(__name__)


async def run_repository_setup(
    driver: SandboxDriverProtocol, session_id: str, folder: str, event_bus: EventBusProtocol
) -> str | None:
    """Run the cloned repository's own setup (``.majordome/setup.sh`` / devcontainer hooks), once.

    Returns a note for the agent: what ran and whether it worked, or None when the
    repository declares no setup.
    """
    plan = await find_setup_plan(driver, session_id, folder)
    if plan is None:
        return None
    await event_bus.publish(
        SessionEvent(
            session_id=session_id,
            event_type=EventType.STATUS_CHANGED,
            payload={
                "status": "running",
                "message": f"Running repository setup ({plan.source})...",
            },
        )
    )
    ok, output = await run_setup(driver, session_id, plan, folder)
    if ok:
        return f"Repository setup ({plan.source}) completed." + (
            "" if output == "already done" else f"\n{output}"
        )
    return f"Repository setup ({plan.source}) failed; the workspace may be incomplete:\n{output}"


def _session_metadata(record: SessionRecord | None) -> dict[str, Any]:
    return record.metadata if record is not None and isinstance(record.metadata, dict) else {}


async def _start_sandbox_or_report(
    driver: SandboxDriverProtocol, event_bus: EventBusProtocol, session_id: str
) -> None:
    """Start the sandbox; on failure tell the cockpit why before the error propagates.

    The error also reaches the agent as a failed tool result, but the person should not have
    to wait for the model to paraphrase it (a bad image name is theirs to fix).
    """
    try:
        await driver.start_sandbox(session_id)
    except SandboxError as err:
        await event_bus.publish(
            SessionEvent(
                session_id=session_id,
                event_type=EventType.SANDBOX_STATE,
                payload={"state": "failed", "message": str(err)},
            )
        )
        raise


def _in_effect(applied: dict[str, Any], pending: frozenset[str]) -> dict[str, Any]:
    """What to record as applied: what still waits is not, so that it is tried again."""
    waiting: set[str] = set()
    if "network" in pending:
        waiting |= {APPLIED_NETWORK_KEY}
    if "specification" in pending:
        waiting |= {APPLIED_SPECIFICATION_KEY, APPLIED_TYPE_KEY}
    return {key: value for key, value in applied.items() if key not in waiting}


async def _is_kept_in_use(
    driver: SandboxDriverProtocol,
    event_bus: EventBusProtocol,
    store: SessionStoreProtocol,
    spec: WorkspaceSpec,
    applied: dict[str, Any],
) -> bool:
    """Start the sandbox to ``spec``; True when the running one stays as it is for now, because
    something runs in it. It is set up already."""
    await driver.ensure_workspace(spec)
    await _start_sandbox_or_report(driver, event_bus, spec.session_id)
    pending = driver.pending_changes(spec.session_id)
    if pending and (in_effect := _in_effect(applied, pending)):
        await store.mutate_session(spec.session_id, spec.tenant_org_id, _with_metadata(in_effect))
    return bool(pending)


async def _say_ready(event_bus: EventBusProtocol, session_id: str) -> None:
    await event_bus.publish(
        SessionEvent(
            session_id=session_id,
            event_type=EventType.STATUS_CHANGED,
            payload={
                "status": "ready",
                "sandbox_status": "running",
                "message": "Sandbox workspace initialized.",
            },
        )
    )


async def provision_session_sandbox(
    *,
    store: SessionStoreProtocol,
    driver: SandboxDriverProtocol,
    event_bus: EventBusProtocol,
    db_mgr: Any,
    git_engine: Any,
    session_id: str,
    binding: Any,
    egress: EgressPolicy,
    parent_session_id: str | None = None,
    check_specification: bool = False,
) -> set[str]:
    """Bring the session's sandbox up: workspace and credentials.

    The workspace starts blank; the agent clones what it needs. Idempotent. A turn calls it
    lazily on the first tool that needs a sandbox; creating a session with ``prepare_sandbox``
    calls it straight away, so the sandbox is warm while the person types the first instruction.

    A subagent's own sandbox has no session record: it runs under the rules (network, image,
    owner) of its parent's, never under the ones a record without any choice would give.

    One in which something runs is kept until nothing does (``driver.pending_changes``): what
    waits is not recorded as applied, and is tried again.

    A running sandbox is left alone, except when its network rules changed, or, with
    ``check_specification``, when it is not what the session now asks for (image, limits, the
    harness tools and their vendor's hosts). A turn checks that once, before its first use, so a
    choice changed while it works never restarts the sandbox under its running commands.

    Returns the kept plan files that could not be written back (``restore_working_memory``).
    """
    s_rec = await store.get_session(session_id, include_history=False)
    ruled_by = s_rec
    if s_rec is None and parent_session_id not in (None, session_id):
        ruled_by = await store.get_session(str(parent_session_id), include_history=False)
    if ruled_by is None:
        # Deleted while its turn or its subagent still worked: nothing would ever clean it up.
        raise SandboxError("The session this sandbox works for no longer exists.")
    metadata = _session_metadata(ruled_by)
    allowlist = session_allowlist(egress, metadata, git_engine)
    network = network_fingerprint(allowlist, egress.block_internal_subnets)
    # The stored status can be stale (the idle reaper hibernates sandboxes), so
    # trust the driver, not the record. A sandbox provisioned under another network
    # policy (or before one was recorded) goes through the driver again, which replaces it.
    alive = bool(
        s_rec
        and s_rec.sandbox_status == SandboxStatus.RUNNING
        and await driver.get_status(session_id) == SandboxStatus.RUNNING
    )
    running = alive and metadata.get(APPLIED_NETWORK_KEY) == network
    if running and not check_specification:
        return set()
    t_user, t_org = ruled_by.tenant_user_id, ruled_by.tenant_org_id
    image, sandbox_type, sandbox_cfg = await _sandbox_choice(db_mgr, t_org, ruled_by, binding)
    spec = _workspace_spec(
        session_id,
        t_org,
        t_user,
        image,
        sandbox_type,
        sandbox_cfg,
        allowlist,
        egress.block_internal_subnets,
    )
    # A harness runs in the session's sandbox, never in a subagent's.
    if ruled_by is s_rec:
        spec = with_harness(spec, binding)
    specification = specification_fingerprint(spec)
    # A sandbox that only has the harness tools on top of what is asked is kept: an unused
    # read-only mount is no reason to end what runs in it.
    also_kept = specification_fingerprint(replace(spec, harness_tools=HARNESS_TOOLS_IMAGE))
    applied_type = sandbox_type.id if sandbox_type else ""
    if running and metadata.get(APPLIED_SPECIFICATION_KEY) in (specification, also_kept):
        if s_rec and metadata.get(APPLIED_TYPE_KEY) != applied_type:
            await store.mutate_session(
                session_id, t_org, _with_metadata({APPLIED_TYPE_KEY: applied_type})
            )
        return set()
    applied = {
        APPLIED_NETWORK_KEY: network,
        APPLIED_SPECIFICATION_KEY: specification,
        APPLIED_TYPE_KEY: applied_type,
    }
    # One known to wait is looked at again without a word: this comes before every tool call.
    if alive and driver.pending_changes(session_id):
        if await _is_kept_in_use(driver, event_bus, store, spec, applied):
            return set()
    # Transports surface this as their "working" indicator (Slack status loader).
    await event_bus.publish(
        SessionEvent(
            session_id=session_id,
            event_type=EventType.STATUS_CHANGED,
            payload={
                "status": "running",
                "message": "Spinning up sandbox environment...",
            },
        )
    )
    member_prefs = await effective_settings(db_mgr, t_org, "user_preferences", t_user)
    git_bundle = await resolve_session_git_credentials(
        user_id=t_user,
        org_id=t_org,
        git_engine=git_engine,
        db_mgr=db_mgr,
        user_overrides=member_prefs,
        repo=_repo_slug(ruled_by.git_repo),
    )
    await enforce_running_sandbox_quota(
        store,
        driver,
        org_id=t_org,
        session_id=session_id,
        limit=int(sandbox_cfg.get("max_running_sandboxes") or 0),
    )
    if await _is_kept_in_use(driver, event_bus, store, spec, applied) and alive:
        await _say_ready(event_bus, session_id)
        return set()
    if await store.get_session(ruled_by.session_id, include_history=False) is None:
        await driver.destroy_workspace(session_id)
        raise SandboxError("The session this sandbox works for was deleted.")
    await inject_git_credentials_into_sandbox(
        driver,
        session_id,
        git_bundle,
        org_id=t_org,
        user_id=t_user,
        api_url=github_api_url_of(git_engine),
    )
    # Files attached while there was no sandbox to copy them into.
    await AttachmentService(db_mgr, driver).copy_to_sandbox(session_id, ruled_by.session_id, t_org)
    unrestored: set[str] = set()
    if s_rec:

        def mark_running(record: SessionRecord) -> None:
            record.sandbox_status = SandboxStatus.RUNNING
            record.metadata = {
                **(record.metadata or {}),
                **_in_effect(applied, driver.pending_changes(session_id)),
            }

        await store.mutate_session(session_id, s_rec.tenant_org_id, mark_running)
        await materialise_session_files(
            await turn_session_file_store(db_mgr, t_org), driver, session_id, t_org
        )
        unrestored = await restore_working_memory(driver, session_id, s_rec.metadata)
    await _say_ready(event_bus, session_id)
    return unrestored


async def _expand_slash_command(
    prompt: str,
    db_mgr: Any,
    org_id: str,
    user_id: str,
    allowed_skill_ids: Sequence[str],
    agent_team_id: str | None = None,
) -> str:
    """The instruction the model receives: ``/skill args`` becomes the skill's text."""
    invocation = parse_slash_command(prompt)
    if invocation is None:
        return prompt
    skill = await _find_visible_skill(
        db_mgr,
        org_id,
        user_id,
        invocation.name,
        allowed_ids=allowed_skill_ids,
        agent_team_id=agent_team_id,
    )
    if skill is None or skill.runtime != "text" or not skill.body:
        return prompt
    return expand_skill(skill.body, invocation.arguments)


def _resources(sandbox_type: SandboxEntry | None, sandbox_cfg: dict[str, Any]) -> ResourceLimits:
    """The sandbox's resources: its type's (set by administrators in the catalogue), else the
    organization's. Agents set none of their own: they pick a type."""
    own = sandbox_type or SandboxEntry(id="", org_id="", name="", image="")
    cpu = float(own.cpu_limit or sandbox_cfg["cpu_limit"])
    memory = own.memory_limit or str(sandbox_cfg["memory_limit"])
    return ResourceLimits(
        cpu_cores=cpu,
        memory_limit=memory,
        disk_size=own.disk_size
        or str(sandbox_cfg.get("disk_size") or "")
        or ResourceLimits().disk_size,
    )


def _with_metadata(values: dict[str, Any]) -> Callable[[SessionRecord], None]:
    def record(session: SessionRecord) -> None:
        session.metadata = {**_session_metadata(session), **values}

    return record


async def _sandbox_choice(
    db_mgr: Any, org_id: str, s_rec: SessionRecord | None, binding: Any
) -> tuple[str, SandboxEntry | None, dict[str, Any]]:
    """The session's image and sandbox type (refused when the catalogue does not offer it)."""
    sandbox_cfg = await effective_settings(db_mgr, org_id, "sandboxes")
    catalogue = SandboxCatalogue(db_mgr)
    attribution = binding.policy.attribution
    chosen = await catalogue.chosen(
        org_id,
        session_sandbox_id=_session_metadata(s_rec).get("sandbox_id"),
        session_image=s_rec.container_image if s_rec else None,
        agent_sandbox_id=binding.sandbox_id,
        teams=await turn_teams(db_mgr, org_id, attribution.requester_user_id, attribution.team_id),
    )
    image = (
        (chosen.image if chosen else None)
        or (s_rec.container_image if s_rec else None)
        or (await catalogue.default(org_id)).image
    )
    # A chosen type is in the catalogue by definition (a team's image is offered to its team).
    if chosen is None and not await catalogue.image_is_offered(
        org_id, image, [str(p) for p in sandbox_cfg.get("allowed_images") or ()]
    ):
        raise ValueError(
            f"Sandbox image '{image}' is not in the organization's sandbox catalogue. "
            "An administrator can add it under Settings > Organization > Sandboxes."
        )
    return image, chosen or await catalogue.resolve(org_id, image=image), dict(sandbox_cfg)


def _workspace_spec(
    session_id: str,
    org_id: str,
    user_id: str,
    image: str,
    sandbox_type: SandboxEntry | None,
    sandbox_cfg: dict[str, Any],
    egress_allowed_cidrs: Sequence[str],
    block_internal_subnets: bool,
) -> WorkspaceSpec:
    return WorkspaceSpec(
        session_id=session_id,
        tenant_org_id=org_id,
        tenant_user_id=user_id,
        container_image=image,
        resources=_resources(sandbox_type, sandbox_cfg),
        profile=sandbox_type.profile if sandbox_type else "",
        # Data-egress governance (G5): carry the org's computed allowlist
        # onto the workspace spec so the driver can enforce it.
        egress_allowlist=list(egress_allowed_cidrs),
        block_internal_subnets=block_internal_subnets,
        require_non_root=bool(sandbox_cfg["require_non_root"]),
        # Git reaches GitHub through the platform's gateway, whatever the egress policy.
        platform_endpoints=[gateway_endpoint()],
    )


# The hosts a harness CLI calls directly (never through the platform), added to a restricted
# organization's allowlist only for the sandboxes of agents that run that harness.
HARNESS_EGRESS: dict[str, tuple[str, ...]] = {
    "claude_code": ("api.anthropic.com", "claude.ai", "statsig.anthropic.com"),
    "codex": ("api.openai.com", "chatgpt.com", "auth.openai.com"),
}


def with_harness(spec: WorkspaceSpec, binding: Any) -> WorkspaceSpec:
    """The workspace of an agent that runs a harness in its sandbox: the tools mounted, and its
    vendor reachable under an egress allowlist."""
    policy = getattr(binding, "policy", None)
    harness = getattr(policy, "harness", None)
    if harness is None or harness.host != "sandbox":
        return spec
    allowlist = list(spec.egress_allowlist)
    if allowlist:
        allowlist += [h for h in HARNESS_EGRESS.get(harness.kind, ()) if h not in allowlist]
    return replace(spec, harness_tools=HARNESS_TOOLS_IMAGE, egress_allowlist=allowlist)


def requester_binding(requester_id: str | None) -> AgentBinding:
    """The binding of a sandbox no agent asked for: provisioning reads the requester from it
    (team types, quotas), so it carries that person and nothing else."""
    attribution = ModelAttribution(requester_user_id=requester_id)
    return AgentBinding(id="", policy=TurnPolicy(attribution=attribution))


async def child_workspace_spec(
    store: SessionStoreProtocol,
    db_mgr: Any,
    session_id: str,
    child_id: str,
    binding: Any,
    egress: EgressPolicy,
    git_engine: Any,
) -> WorkspaceSpec:
    """The workspace of a subagent's own sandbox: the session's image, resources and egress
    rules, so isolating a child never loosens what its sandbox may reach."""
    s_rec = await store.get_session(session_id, include_history=False)
    if s_rec is None:
        raise ValueError(f"no session {session_id}")
    return await _spec_under_rules_of(s_rec, child_id, db_mgr, binding, egress, git_engine)


async def fork_workspace_spec(
    db_mgr: Any, fork: SessionRecord, requester_id: str | None, git_engine: Any
) -> WorkspaceSpec:
    """The workspace a fork is seeded into, under the rules (network, image, resources) its
    first turn will apply: a copied mission choice and the organization's own hold already."""
    governance, _ = await load_org_config(db_mgr, fork.tenant_org_id, "governance")
    return await _spec_under_rules_of(
        fork,
        fork.session_id,
        db_mgr,
        requester_binding(requester_id),
        EgressPolicy.from_settings(governance),
        git_engine,
    )


async def _spec_under_rules_of(
    record: SessionRecord,
    session_id: str,
    db_mgr: Any,
    binding: Any,
    egress: EgressPolicy,
    git_engine: Any,
) -> WorkspaceSpec:
    image, sandbox_type, sandbox_cfg = await _sandbox_choice(
        db_mgr, record.tenant_org_id, record, binding
    )
    return _workspace_spec(
        session_id,
        record.tenant_org_id,
        record.tenant_user_id,
        image,
        sandbox_type,
        sandbox_cfg,
        session_allowlist(egress, record.metadata, git_engine),
        egress.block_internal_subnets,
    )


async def session_sandbox_resources(
    db_mgr: Any, s_rec: SessionRecord, binding: Any
) -> ResourceLimits:
    """The CPU and memory the session's sandbox runs with."""
    _, sandbox_type, sandbox_cfg = await _sandbox_choice(
        db_mgr, s_rec.tenant_org_id, s_rec, binding
    )
    return _resources(sandbox_type, sandbox_cfg)
