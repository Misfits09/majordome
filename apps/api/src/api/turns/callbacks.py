"""The per-turn collaborators the agent's tools call back into (sandbox, KB, skills, GitHub)."""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from dataclasses import replace
from typing import Any, TypedDict

from agent_core.context import current_execution_ctx

from api.services import repository_skills
from api.services.agent_sessions import BoundAgentSessions, session_agents_store
from api.services.artifacts import get_artifact_store
from api.services.forge_access import forge_access_of
from api.services.git_credentials import (
    GitCredentialBundle,
    inject_git_credentials_into_sandbox,
)
from api.services.git_gateway_env import github_api_url_of
from api.services.github_read_access import github_read_access
from api.services.github_watches import (
    AUTO_FIX_KEY,
    GithubWatchStore,
    record_publication,
    watch_callbacks,
)
from api.services.github_write_access import github_write_access
from api.services.harness.launch import (
    credential_health_callback,
    launch_callback,
    quota_callback,
    thread_callback,
)
from api.services.knowledge import search_knowledge
from api.services.memory import (
    configured_embedding_model,
    memory_line,
    memory_service_for,
    personal_memory_user,
)
from api.services.mission_checks import checks_refusal_of
from api.services.opened_repositories import remember_opened
from api.services.plan_approval import plan_decision_reader
from api.services.process_tracker import ProcessTracker
from api.services.proposals import BoundProposals
from api.services.repo_setup import repository_devcontainer_image
from api.services.repository_setups import RepositorySetupStore
from api.services.repository_setups import prepare_folder as prepare_repository_folder
from api.services.sandbox_catalogue import SandboxCatalogue
from api.services.session_env import remember_agent_env
from api.services.session_files import BoundSessionFiles, turn_session_file_store
from api.services.session_support import choose_active_repository, remember_active_repository
from api.services.session_updates import publish_session_update
from api.services.settings import effective_settings
from api.services.skill_files import load_with_files
from api.services.skills import test_skill_execution
from api.services.skills_lookup import _find_visible_skill, list_visible_skills
from api.services.slash_commands import fill_arguments
from api.services.teams import turn_viewer
from api.services.tool_loading import (
    remember_guidance_read,
    remember_loaded,
    remember_skills_read,
)
from api.turns.context import TurnContext, publisher_of
from api.turns.provisioning import provision_session_sandbox, run_repository_setup
from api.turns.remembered_approvals import remembered_approval_callbacks
from api.turns.subagent_callbacks import subagent_callbacks
from api.turns.waits import build_wait_for
from specifications.interfaces.agent import (
    ExternalToolProvider,
    FolderSetupOutcome,
    GithubAccess,
    ReviewBase,
    SkillInstructions,
    TurnCallbacks,
)
from specifications.interfaces.events import EventType, SessionEvent
from specifications.interfaces.sandbox import SandboxDriverProtocol, SandboxStatus
from specifications.interfaces.session import (
    ArtifactStoreProtocol,
    SessionArtifact,
    SessionRecord,
)

logger = logging.getLogger(__name__)


def _truncate_artifact_preview(text: str, max_len: int = 500) -> str:
    if len(text) <= max_len:
        return text
    return text[:max_len] + "..."


def _make_artifact_callbacks(
    art_store: ArtifactStoreProtocol,
    event_bus: Any,
    session_id: str,
    hide: Callable[[str], str] = str,
) -> tuple[
    Callable[[SessionArtifact], Awaitable[SessionArtifact]],
    Callable[[str, str, str, str], Awaitable[SessionArtifact | None]],
]:
    async def _create(artifact: SessionArtifact) -> SessionArtifact:
        # An artifact may be filled from a sandbox file: no secret variable's value goes in.
        artifact = replace(artifact, content=hide(artifact.content))
        saved = await art_store.create_artifact(artifact)
        if event_bus:
            await event_bus.publish(
                SessionEvent(
                    session_id=session_id,
                    event_type=EventType.ARTIFACT_CREATED,
                    payload={
                        "id": saved.id,
                        "title": saved.title,
                        "filename": saved.filename,
                        "artifact_type": saved.artifact_type,
                        "version": saved.version,
                        "content": _truncate_artifact_preview(saved.content),
                        "metadata": saved.metadata,
                        "created_at": saved.created_at,
                    },
                ),
            )
        return saved

    async def _update(
        target_session_id: str, artifact_id: str, target_org: str, content: str
    ) -> SessionArtifact | None:
        updated = await art_store.update_artifact(
            target_session_id, artifact_id, target_org, hide(content)
        )
        if updated and event_bus:
            await event_bus.publish(
                SessionEvent(
                    session_id=session_id,
                    event_type=EventType.ARTIFACT_UPDATED,
                    payload={
                        "id": updated.id,
                        "title": updated.title,
                        "filename": updated.filename,
                        "artifact_type": updated.artifact_type,
                        "version": updated.version,
                        "content": _truncate_artifact_preview(updated.content),
                        "updated_at": updated.updated_at,
                    },
                ),
            )
        return updated

    return _create, _update


async def repository_extras(
    db_mgr: Any,
    store: Any,
    driver: SandboxDriverProtocol,
    session_id: str,
    org_id: str,
    folder: str,
    sandbox_cfg: dict[str, Any],
    general: dict[str, Any],
    review_base: ReviewBase | None = None,
) -> list[str]:
    """What a fresh clone brings besides its files: the dev container image the session switches
    to (``sandboxes.use_devcontainer_image``) and the repository's skills
    (``general.repository_skills``), as notes for the clone's result."""
    notes: list[str] = []
    if sandbox_cfg.get("use_devcontainer_image", True):
        if switched := await _switch_to_devcontainer_image(
            db_mgr, store, driver, session_id, org_id, folder, sandbox_cfg
        ):
            notes.append(switched)
    if general.get("repository_skills", True):
        found = await repository_skills.discover(driver, session_id, folder, review_base)
        if found:
            await store.mutate_session(session_id, org_id, repository_skills.remember(found))
            notes.append(repository_skills.describe(found, folder))
    return notes


async def _switch_to_devcontainer_image(
    db_mgr: Any,
    store: Any,
    driver: SandboxDriverProtocol,
    session_id: str,
    org_id: str,
    folder: str,
    sandbox_cfg: dict[str, Any],
) -> str | None:
    """Run the session on the image the repository's dev container names, when the
    organization's sandbox catalogue offers it. The workspace volume is kept; the sandbox
    restarts on the new image at the next command."""
    image = await repository_devcontainer_image(driver, session_id, folder)
    record = await store.get_session(session_id, include_history=False)
    if not image or record is None or record.container_image == image:
        return None
    allowed = [str(p) for p in sandbox_cfg.get("allowed_images") or ()]
    if not await SandboxCatalogue(db_mgr).image_is_offered(org_id, image, allowed):
        return (
            f"{folder}'s dev container uses the image {image}, which your organization's sandbox "
            "catalogue does not offer: the sandbox keeps its image."
        )

    def use_image(stored: SessionRecord) -> None:
        stored.container_image = image
        stored.sandbox_status = SandboxStatus.HIBERNATED

    await store.mutate_session(session_id, org_id, use_image)
    await driver.hibernate_sandbox(session_id)
    return (
        f"The sandbox now runs {folder}'s dev container image ({image}); it restarts on it at "
        "your next command, with the workspace as it is."
    )


async def turn_session_files(db_mgr: Any, session_id: str, org_id: str) -> BoundSessionFiles:
    """The session's durable files, bounded by ``general.session_files_max_mb``."""
    return BoundSessionFiles(await turn_session_file_store(db_mgr, org_id), session_id, org_id)


def _agent_sessions(ctx: TurnContext) -> BoundAgentSessions | None:
    """The agent's other sessions, when its ``reads_agent_sessions`` switch is on."""
    agent_id = ctx.binding.id
    if not ctx.binding.policy.reads_agent_sessions or not agent_id:
        return None
    return BoundAgentSessions(
        participation=session_agents_store(ctx.req.db_mgr),
        sessions=ctx.req.store,
        audit=ctx.audit,
        org_id=ctx.session.tenant_org_id,
        agent_id=agent_id,
        current_session_id=ctx.session_id,
        actor_user_id=publisher_of(ctx),
    )


def _proposals(ctx: TurnContext) -> BoundProposals | None:
    """Staging changes to the agent's instructions and skills, when its switch is on."""
    agent_id = ctx.binding.id
    if not ctx.binding.policy.proposes_changes or not agent_id:
        return None
    return BoundProposals(
        db_mgr=ctx.req.db_mgr,
        org_id=ctx.session.tenant_org_id,
        agent_id=agent_id,
        session_id=ctx.session_id,
        requested_by=publisher_of(ctx),
        audit=ctx.audit,
    )


def _say_unrestored(ctx: TurnContext, lost: set[str]) -> None:
    """Keep the copies of the plan files the workspace lacks, and tell the agent with its
    next step: the turn's note has already been said."""
    ctx.state.unrestored |= lost
    if turn := current_execution_ctx.get():
        files = " and ".join(f".majordome/{part.upper()}.md" for part in sorted(lost))
        turn.folders_pending[".majordome"] = (
            f"{files}, kept from earlier turns, could not be written back to the workspace. "
            "Write it again from the copy you were given before you rely on it or change it."
        )


def _sandbox_provisioner(
    ctx: TurnContext, git_bundle: GitCredentialBundle
) -> Callable[[str], Awaitable[None]]:
    """Brings up the session's sandbox, or one that works for it (a subagent's own)."""
    req, session = ctx.req, ctx.session
    # The sandboxes other than the session's that this turn brought up: no session record says
    # so, and neither their rules nor their credentials change until it ends.
    ready: set[str] = set()
    # Sandboxes already compared with what the session asks for, in this turn.
    checked: set[str] = set()

    async def ensure_sandbox(target_session_id: str) -> None:
        assert req.driver is not None
        if (
            target_session_id in ready
            and await req.driver.get_status(target_session_id) == SandboxStatus.RUNNING
        ):
            return
        lost = await provision_session_sandbox(
            store=req.store,
            driver=req.driver,
            event_bus=req.event_bus,
            db_mgr=req.db_mgr,
            git_engine=req.git_engine,
            session_id=target_session_id,
            binding=ctx.binding,
            egress=ctx.governance.egress,
            parent_session_id=ctx.session_id,
            check_specification=target_session_id not in checked,
        )
        checked.add(target_session_id)
        if lost and target_session_id == ctx.session_id:
            _say_unrestored(ctx, lost)
        publisher = publisher_of(ctx)
        if publisher != session.tenant_user_id:
            # Provisioning sets the owner's git access up; this turn publishes as its requester.
            await inject_git_credentials_into_sandbox(
                req.driver,
                target_session_id,
                git_bundle,
                org_id=session.tenant_org_id,
                user_id=publisher,
                api_url=github_api_url_of(req.git_engine),
            )
        if target_session_id != ctx.session_id:
            ready.add(target_session_id)

    return ensure_sandbox


def _skill_arguments(args: dict[str, Any]) -> str:
    """``execute_skill``'s arguments as the text an instruction skill's ``$ARGUMENTS`` takes."""
    if len(args) == 1:
        return str(next(iter(args.values())))
    return "; ".join(f"{key}: {value}" for key, value in args.items())


async def _repository_skill(
    ctx: TurnContext,
    ensure_sandbox: Callable[[str], Awaitable[None]],
    name: str,
    args: dict[str, Any],
) -> str | SkillInstructions:
    record = await ctx.req.store.get_session(ctx.session_id, include_history=False)
    # A released sandbox is started for it: the skill's file is in the workspace.
    if ctx.req.driver is not None and repository_skills.is_known(record, name):
        await ensure_sandbox(ctx.session_id)
    try:
        text = await repository_skills.read_skill(
            ctx.req.driver, record, name, ctx.binding.policy.review_base
        )
    except repository_skills.SkillUnreadableError:
        return (
            f"Skill '{name}' could not be read from the repository: the sandbox did not "
            "answer. Try again."
        )
    if not text:
        return f"Skill '{name}' not found."
    return SkillInstructions(name, fill_arguments(text, _skill_arguments(args)), text)


async def build_turn_callbacks(
    ctx: TurnContext, git_bundle: GitCredentialBundle, external_tools: ExternalToolProvider | None
) -> TurnCallbacks:
    """Bind this turn's tools to its session, organization and credentials."""
    req, session, binding = ctx.req, ctx.session, ctx.binding
    store, event_bus, db_mgr, driver = req.store, req.event_bus, req.db_mgr, req.driver
    ensure_sandbox = _sandbox_provisioner(ctx, git_bundle)

    async def rename(target_session_id: str, new_title: str) -> None:

        def set_title(record: SessionRecord) -> None:
            record.title = new_title

        if await store.mutate_session(target_session_id, session.tenant_org_id, set_title):
            await publish_session_update(
                event_bus, target_session_id, session.tenant_org_id, {"title": new_title}
            )

    async def kb_search(query: str, kb_id: str | None = None, limit: int = 5) -> str:
        if not db_mgr:
            return f"No knowledge base entries matched '{query}'."
        memory_settings = await effective_settings(db_mgr, session.tenant_org_id, "memory")
        # The owner's personal and team collections are theirs: once anyone else takes part,
        # only the organization's are searched.
        turn = current_execution_ctx.get()
        member = "" if turn is not None and turn.others_spoke else session.tenant_user_id
        viewer = await turn_viewer(
            db_mgr,
            session.tenant_org_id,
            member,
            binding.policy.attribution.team_id,
        )
        return await search_knowledge(
            db_mgr,
            org_id=session.tenant_org_id,
            user_id=member,
            query_text=query,
            kb_ref=kb_id,
            limit=limit,
            allowed_kb_ids=binding.knowledge_base_ids,
            embedding_model=configured_embedding_model(memory_settings),
            team_ids=tuple(sorted(viewer.teams)),
        )

    async def list_skills() -> list[tuple[str, str]]:
        return await list_visible_skills(
            db_mgr,
            session.tenant_org_id,
            session.tenant_user_id,
            binding.skill_ids,
            binding.policy.attribution.team_id,
        )

    async def execute_skill(skill_name: str, args: dict[str, Any]) -> str | SkillInstructions:
        skill = await _find_visible_skill(
            db_mgr,
            session.tenant_org_id,
            session.tenant_user_id,
            skill_name,
            allowed_ids=binding.skill_ids,
            agent_team_id=binding.policy.attribution.team_id,
        )
        if skill is None:
            # A skill of a repository the session cloned (``.majordome/skills``), read now.
            return await _repository_skill(ctx, ensure_sandbox, skill_name, args)
        if skill.runtime == "python" and skill.code:
            # Only code needs the sandbox; an instructions skill is just read back.
            if driver is not None:
                await ensure_sandbox(ctx.session_id)
            ok, out, _, _ = await test_skill_execution(
                driver, ctx.session_id, skill_name, skill.code, args
            )
            return out if ok else f"Skill execution error: {out}"
        if not skill.body.strip():
            return f"Skill '{skill_name}' has no content."
        text = await load_with_files(
            db_mgr,
            session.tenant_org_id,
            skill.id,
            skill_name,
            skill.body,
            driver=driver,
            session_id=ctx.session_id,
            prepare=ensure_sandbox,
        )
        return SkillInstructions(skill_name, fill_arguments(text, _skill_arguments(args)), text)

    github_watch, github_unwatch = watch_callbacks(
        GithubWatchStore(db_mgr),
        session.tenant_org_id,
        ctx.session_id,
        session.tenant_user_id,
        # A session a trigger started wakes on its pull request's CI and reviews only when the
        # trigger opted in (``auto_fix``); otherwise they are shown at its next turn.
        may_wake=(session.metadata or {}).get(AUTO_FIX_KEY, True) is not False,
    )

    sandbox_settings = await effective_settings(db_mgr, session.tenant_org_id, "sandboxes")

    async def processes_changed(target_session_id: str) -> None:
        await ProcessTracker.for_app(db_mgr, event_bus).refresh(
            target_session_id,
            session.tenant_org_id,
            driver,
            keepalive_seconds=float(sandbox_settings["process_keepalive_minutes"]) * 60,
        )

    wait_for = build_wait_for(
        ctx.session_id, event_bus, github_watch, ctx=ctx, git_bundle=git_bundle
    )
    art_store = get_artifact_store(db_mgr)
    _create_artifact, _update_artifact = _make_artifact_callbacks(
        art_store,
        event_bus,
        ctx.session_id,
        ctx.redactor.hide if getattr(ctx, "redactor", None) is not None else str,
    )
    session_files = await turn_session_files(db_mgr, ctx.session_id, session.tenant_org_id)
    agent_sessions = _agent_sessions(ctx)
    proposals = _proposals(ctx)

    # (`bind_context_memory_callbacks` in main.py); it resolves the tenant from the turn's
    # execution context, so every path (web, Slack, webhooks) shares it.
    return TurnCallbacks(
        ensure_sandbox=ensure_sandbox if driver else None,
        rename=rename,
        kb_search=kb_search,
        execute_skill=execute_skill,
        list_skills=list_skills,
        external_tools=external_tools,
        github_access=_github_read_access(ctx, git_bundle),
        github_write_access=_github_write_access(ctx, git_bundle),
        forge_access=forge_access_of(git_bundle),
        github_watch=github_watch,
        github_unwatch=github_unwatch,
        wait_for=wait_for,
        create_artifact=_create_artifact,
        update_artifact=_update_artifact,
        get_artifact=art_store.get_artifact,
        list_artifacts=art_store.list_artifacts,
        session_files=session_files,
        agent_sessions=agent_sessions,
        proposals=proposals,
        plan_decision=plan_decision_reader(
            store,
            db_mgr,
            session.tenant_org_id,
            binding.policy.attribution.requester_user_id or session.tenant_user_id,
        ),
        **_session_record_callbacks(ctx),
        **remembered_approval_callbacks(ctx),
        processes_changed=processes_changed if driver else None,
        max_background_processes=int(sandbox_settings["max_background_processes"]),
        **await subagent_callbacks(ctx),
        redact_tool_output=ctx.redactor.redact_text
        if getattr(ctx, "redactor", None) is not None
        else None,
        redact_prose=ctx.redactor.scrub if getattr(ctx, "redactor", None) is not None else None,
        **_harness_callbacks(ctx),
    )


def _harness_callbacks(ctx: TurnContext) -> dict[str, Any]:
    """An external harness's launch, thread and quota collaborators (none for the native loop)."""
    if ctx.binding.policy.harness is None:
        return {}
    return {
        "harness_launch": launch_callback(ctx),
        "harness_thread": thread_callback(ctx),
        "harness_quota": quota_callback(ctx),
        "harness_credential_health": credential_health_callback(ctx),
    }


class _SessionRecordCallbacks(TypedDict):
    repository_cloned: Callable[[str, str], Awaitable[str | None]] | None
    repository_opening: Callable[[str, str, str | None], Awaitable[None]]
    active_repository_chosen: Callable[[str, str], Awaitable[None]] | None
    tools_loaded: Callable[[str, list[str]], Awaitable[None]]
    guidance_read: Callable[[str, dict[str, str]], Awaitable[None]]
    skills_read: Callable[[str, dict[str, str]], Awaitable[None]]
    agent_env_changed: Callable[[str, dict[str, str]], Awaitable[None]]
    branch_published: Callable[[str, str, str, str], Awaitable[None]]
    prepare_folder: Callable[[str, str], Awaitable[FolderSetupOutcome | None]] | None


def _session_record_callbacks(ctx: TurnContext) -> _SessionRecordCallbacks:
    """What the turn's tools record on the session for its later turns."""
    req, session = ctx.req, ctx.session
    store, driver, org = req.store, req.driver, session.tenant_org_id

    async def repository_cloned(target_session_id: str, folder: str) -> str | None:
        assert driver is not None
        await remember_active_repository(store, target_session_id, org, folder)
        notes: list[str] = []
        sandbox_cfg = await effective_settings(req.db_mgr, org, "sandboxes")
        if sandbox_cfg.get("run_repo_setup"):
            setup_res = await run_repository_setup(driver, target_session_id, folder, req.event_bus)
            if setup_res:
                notes.append(setup_res)
        if proj_mem := await _recall_project_memory_for_repo(
            req.db_mgr, org, target_session_id, folder
        ):
            notes.append(proj_mem)
        general = await effective_settings(req.db_mgr, org, "general")
        notes.extend(
            await repository_extras(
                req.db_mgr,
                store,
                driver,
                target_session_id,
                org,
                folder,
                sandbox_cfg,
                general,
                ctx.binding.policy.review_base,
            )
        )
        try:
            from agent_core.tools.builtin.workspace import sync_workspace_manifest

            await sync_workspace_manifest(driver, target_session_id, active_repo=folder)
        except Exception:
            pass
        return "\n\n".join(notes) if notes else None

    async def repository_opening(target_session_id: str, repository: str, ref: str | None) -> None:
        await store.mutate_session(target_session_id, org, remember_opened(repository, ref))

    async def active_repository_chosen(target_session_id: str, folder: str) -> None:
        await choose_active_repository(store, target_session_id, org, folder)

    async def tools_loaded(target_session_id: str, names: list[str]) -> None:
        await store.mutate_session(target_session_id, org, remember_loaded(names))

    async def guidance_read(target_session_id: str, read: dict[str, str]) -> None:
        await store.mutate_session(target_session_id, org, remember_guidance_read(read))

    async def skills_read(target_session_id: str, read: dict[str, str]) -> None:
        await store.mutate_session(target_session_id, org, remember_skills_read(read))

    async def agent_env_changed(target_session_id: str, env: dict[str, str]) -> None:
        await remember_agent_env(store, target_session_id, org, env)

    async def branch_published(target_session_id: str, repo: str, branch: str, sha: str) -> None:
        await record_publication(req.db_mgr, store, org, target_session_id, repo, branch, sha)

    async def prepare_folder(target_session_id: str, folder: str) -> FolderSetupOutcome | None:
        assert driver is not None
        setups = await RepositorySetupStore(req.db_mgr).list(org)
        if not setups:
            return None
        exec_ctx = current_execution_ctx.get()
        env = dict(exec_ctx.agent_env) if exec_ctx is not None else {}
        return await prepare_repository_folder(driver, target_session_id, setups, folder, env)

    return _SessionRecordCallbacks(
        repository_cloned=repository_cloned if driver else None,
        repository_opening=repository_opening,
        active_repository_chosen=active_repository_chosen if driver else None,
        tools_loaded=tools_loaded,
        guidance_read=guidance_read,
        skills_read=skills_read,
        agent_env_changed=agent_env_changed,
        branch_published=branch_published,
        prepare_folder=prepare_folder if driver else None,
    )


def _github_read_access(
    ctx: TurnContext, git_bundle: GitCredentialBundle
) -> Callable[..., Awaitable[GithubAccess]]:
    """Credential for read-only GitHub tools: the App installation for the requested repository
    when it may act on it, else the member's linked token (``github_read_access``)."""

    async def access(repository: str | None = None) -> GithubAccess:
        return await github_read_access(
            ctx.req.git_engine, ctx.req.db_mgr, ctx.session.tenant_org_id, git_bundle, repository
        )

    return access


def _github_write_access(
    ctx: TurnContext, git_bundle: GitCredentialBundle
) -> Callable[[str], Awaitable[GithubAccess]]:
    """Who changes things on GitHub for this turn (``services/github_write_access.py``)."""

    async def access(repository: str) -> GithubAccess:
        return await github_write_access(
            repository,
            engine=ctx.req.git_engine,
            db_mgr=ctx.req.db_mgr,
            org=ctx.session.tenant_org_id,
            publishes_as_member=ctx.binding.policy.git.publishes_as_member,
            git_bundle=git_bundle,
            checks_refusal=checks_refusal_of(ctx.session.metadata),
        )

    return access


async def _recall_project_memory_for_repo(
    db_mgr: Any,
    org: str,
    session_id: str,
    folder: str,
) -> str | None:
    """Recall learned project memories (build/test/lint commands) for the cloned repository."""
    turn = current_execution_ctx.get()
    if db_mgr is None or turn is None:
        return None
    repo_name = folder.rstrip("/").split("/")[-1]
    try:
        service = await memory_service_for(db_mgr, org)
        records = await service.recall(
            org_id=org,
            user_id=personal_memory_user(turn),
            query=f"{repo_name} build test lint setup command",
            limit=5,
            session_id=session_id,
            automatic=True,
        )
        repo_memories = [r for r in records if repo_name.lower() in r.content.lower()]
        if not repo_memories:
            return None
        return f"Project memory for {repo_name}:\n" + "\n".join(map(memory_line, repo_memories))
    except Exception:
        logger.warning("Could not recall the memory of %s", repo_name, exc_info=True)
        return None
