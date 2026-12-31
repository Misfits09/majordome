"""Everything a harness turn needs from the platform (``TurnCallbacks.harness_launch``)."""

from __future__ import annotations

import hashlib
import json
import os
import posixpath
from collections.abc import Awaitable, Callable, Sequence
from typing import TYPE_CHECKING, Any

from api.services.harness.catalogue import resolve_models
from api.services.harness.credentials import HarnessCredentials
from api.services.harness.runners import online_runner, record_runner_quota
from api.services.model_credentials import shared_credential_store
from api.services.settings import effective_settings
from api.services.skill_files import files_of, folder_name
from api.services.skills_lookup import _find_visible_skill, list_visible_skills
from specifications.interfaces.agent import SystemPrompt
from specifications.interfaces.harness import (
    HARNESS_HOME_DIR,
    HARNESS_TOOLS_DIR,
    MAX_SEED_TRANSCRIPT_CHARS,
    HarnessFile,
    HarnessLaunch,
    HarnessSpec,
    HarnessUnavailableError,
)
from specifications.interfaces.llm import ChatMessage, author_of

if TYPE_CHECKING:
    from api.turns.context import TurnContext

# Session metadata: each harness's thread, per host (a runner and a sandbox keep separate CLI
# state, and so does each member's runner), and how much of the conversation the thread had seen
# when it was last used.
THREADS_KEY = "harness_threads"
TOOLS_DIR_ENV = "MAJORDOME_HARNESS_TOOLS_DIR"
MCP_PEER_CHECK_ENV = "MAJORDOME_HARNESS_MCP_PEER_CHECK"
# Platform tools whose CLI counterparts follow them: off for the agent, off for the CLI.
_CLI_COUNTERPARTS: dict[str, tuple[str, ...]] = {
    "file_read": ("Read", "NotebookRead"),
    "grep_search": ("Grep",),
    "glob_files": ("Glob",),
    "list_dir": ("LS",),
    "bash_exec": ("Bash", "BashOutput", "KillShell"),
    "file_write": ("Write",),
    "file_edit": ("Edit", "MultiEdit", "NotebookEdit"),
    "web_fetch": ("WebFetch",),
    "web_search": ("WebSearch",),
    "delegate_subagent": ("Task", "Agent"),
}


def thread_key(kind: str, host: str, requester: str) -> str:
    return f"{kind}:{host}:{requester}" if host == "runner" else f"{kind}:{host}"


def thread_of(
    metadata: dict[str, Any], spec: HarnessSpec, requester: str = ""
) -> tuple[str | None, int]:
    """The session's thread for this harness and host, and the history length it had seen."""
    key = thread_key(spec.kind, spec.host, requester)
    entry = (metadata.get(THREADS_KEY) or {}).get(key)
    if not isinstance(entry, dict) or not entry.get("id"):
        return None, 0
    return str(entry["id"]), int(entry.get("seen") or 0)


def turns_of(metadata: dict[str, Any], spec: HarnessSpec, requester: str = "") -> int:
    """How many platform turns have run on the session's thread for this harness and host."""
    entry = (metadata.get(THREADS_KEY) or {}).get(thread_key(spec.kind, spec.host, requester))
    return int(entry.get("turns") or 0) if isinstance(entry, dict) else 0


NOT_SHOWN = "(Another participant's messages and the answers to them are not shown.)"


def messages_of(history: Sequence[ChatMessage], author: str, owner: str) -> list[ChatMessage]:
    """``history`` as ``author``'s own runner may see it: another person's messages, and what
    was answered to them, are replaced by a note. A message stored without an author is the
    owner's, unless a chat platform named its speaker."""
    kept: list[ChatMessage] = []
    theirs = True
    for message in history:
        if message.role == "user":
            theirs = author_of(message, owner) == author
        if theirs:
            kept.append(message)
        elif not kept or kept[-1].content != NOT_SHOWN:
            kept.append(ChatMessage(role="assistant", content=NOT_SHOWN))
    return kept


def seed_transcript(history: Sequence[ChatMessage], seen: int, prompt: str) -> str:
    """The messages a thread has not seen, bounded, oldest first, without the current one
    (``prompt``): the history ends with it, unless the platform started the turn.

    The newest are kept when it is too long: they matter most to the next answer. A single
    message longer than the budget keeps its end.
    """
    earlier = list(history[seen:])
    if earlier and earlier[-1].role == "user" and earlier[-1].content == prompt:
        earlier.pop()
    unseen = [m for m in earlier if m.role in ("user", "assistant") and (m.content or "").strip()]
    lines: list[str] = []
    used = 0
    for message in reversed(unseen):
        who = "Person" if message.role == "user" else "Assistant"
        text = (message.content or "").strip()
        room = MAX_SEED_TRANSCRIPT_CHARS - used - len(who) - 4
        if room <= 0:
            break
        if len(text) > room:
            text = "…" + text[-(room - 1) :]
        lines.append(f"{who}: {text}")
        used += len(lines[-1]) + 2
    return "\n\n".join(reversed(lines))


def disallowed_cli_tools(
    whitelist: Sequence[str] | None, denied: frozenset[str]
) -> tuple[str, ...]:
    """The CLI's built-in tools whose platform counterparts the turn may not use."""
    blocked: list[str] = []
    for platform_tool, cli_tools in _CLI_COUNTERPARTS.items():
        outside = whitelist is not None and "*" not in whitelist and platform_tool not in whitelist
        if outside or platform_tool in denied:
            blocked.extend(cli_tools)
    return tuple(blocked)


async def skill_files(ctx: TurnContext) -> tuple[HarnessFile, ...]:
    """The agent's instruction skills as ``SKILL.md`` folders (with the files they carry)."""
    session = ctx.session
    team = ctx.binding.policy.attribution.team_id
    files: list[HarnessFile] = []
    for name, description in await list_visible_skills(
        ctx.req.db_mgr, session.tenant_org_id, session.tenant_user_id, ctx.binding.skill_ids, team
    ):
        skill = await _find_visible_skill(
            ctx.req.db_mgr,
            session.tenant_org_id,
            session.tenant_user_id,
            name,
            ctx.binding.skill_ids,
            team,
        )
        if skill is None or (skill.runtime == "python" and skill.code) or not skill.body.strip():
            continue
        folder = f"skills/{folder_name(name)}"
        summary = " ".join((description or name).split())[:900]
        front = f"---\nname: {json.dumps(name)}\ndescription: {json.dumps(summary)}\n---\n\n"
        files.append(HarnessFile(f"{folder}/SKILL.md", front + skill.body.strip() + "\n"))
        for linked in await files_of(ctx.req.db_mgr, session.tenant_org_id, skill.id):
            relative = posixpath.normpath(linked.path)
            if relative.startswith("..") or posixpath.isabs(relative):
                continue
            files.append(HarnessFile(f"{folder}/{relative}", linked.content, linked.executable))
    return tuple(files)


def digest_of(*parts: object) -> str:
    return hashlib.sha256(json.dumps(parts, sort_keys=True, default=str).encode()).hexdigest()[:24]


async def build_launch(ctx: TurnContext, spec: HarnessSpec, prompt: str) -> HarnessLaunch:
    """Resolve the turn's model, credential, instructions, context and files."""
    session = ctx.session
    org_id = session.tenant_org_id
    attribution = ctx.binding.policy.attribution
    requester = attribution.requester_user_id or session.tenant_user_id
    models = await effective_settings(ctx.req.db_mgr, org_id, "models")
    resolved = resolve_models(
        spec.kind,
        spec.model,
        allowed_models=models.get("allowed_models") or (),
        forbidden_models=models.get("forbidden_models") or (),
    )
    # A runner signs in with the member's own login; an API key still travels when the agent
    # pays with one.
    credential = None
    if spec.host != "runner" or spec.auth == "api_key":
        credential = await HarnessCredentials(
            ctx.req.db_mgr, shared_credential_store(ctx.req.db_mgr)
        ).resolve(
            org_id=org_id,
            owner_user_id=session.tenant_user_id,
            requester=requester,
            spec=spec,
            model=resolved.model,
            agent_id=attribution.agent_id,
            team_id=attribution.team_id,
            bindings=attribution.credential_bindings,
            strict_binding=attribution.strict_binding,
        )
    system = ctx.state.system_prompt or SystemPrompt()
    registry = ctx.req.registry
    memories = await registry.build_memory_context(prompt) if registry is not None else ""
    thread_id, seen = thread_of(session.metadata or {}, spec, requester)
    # A runner is one member's machine: it reads and obeys nobody else.
    unseen, history = session.conversation_history[seen:], session.conversation_history
    if spec.host == "runner":
        unseen = messages_of(unseen, requester, session.tenant_user_id)
        history = messages_of(history, requester, session.tenant_user_id)
    files = await skill_files(ctx)
    checklist = session.checklist or (session.metadata or {}).get("checklist") or []
    gate_every_call = bool(
        ctx.binding.policy.gated_tools
        or any(hook.event == "pre_tool" for hook in ctx.binding.policy.hooks)
    )
    reviews = ctx.binding.policy.review_base is not None
    overlay = ctx.req.overlay
    listed = ctx.binding.whitelisted_tools
    blocked = (
        disallowed_cli_tools(listed, frozenset())
        if overlay is None
        else disallowed_cli_tools(overlay.tool_scope(listed), overlay.denied_tools)
    )
    max_budget = (
        ctx.binding.policy.max_turn_cost_usd
        if credential and credential.kind == "api_key"
        else None
    )
    host = None
    if spec.host == "runner":
        # Codex reads its own login file; Claude's token is handed over by the runner itself.
        login = "codex" if spec.kind == "codex" and credential is None else ""
        host = await _runner_host(ctx, requester, login)
    return HarnessLaunch(
        spec=spec,
        model=resolved.model,
        allowed_models=resolved.allowed,
        small_model=resolved.small,
        credential=credential,
        instructions=system.stable,
        context_note="\n\n".join(
            part.strip() for part in (system.dynamic, memories) if part and part.strip()
        ),
        seed_transcript=seed_transcript(unseen, 0, ctx.req.prompt),
        transcript=seed_transcript(history, 0, ctx.req.prompt),
        checklist=tuple(dict(task) for task in checklist if isinstance(task, dict)),
        gate_every_call=gate_every_call,
        ignores_checkout_instructions=reviews,
        thread_id=thread_id,
        thread_turns=turns_of(session.metadata or {}, spec, requester),
        files=files,
        home=HARNESS_HOME_DIR,
        tools_dir=os.getenv(TOOLS_DIR_ENV) or HARNESS_TOOLS_DIR,
        mcp_peer_check=os.getenv(MCP_PEER_CHECK_ENV, "").strip().lower()
        not in ("0", "false", "no", "off"),
        host=host,
        max_budget_usd=max_budget,
        sole_author=requester if spec.serves_one_member else "",
        disallowed_cli_tools=blocked,
        digest=digest_of(
            spec.to_mapping(),
            resolved.model,
            resolved.allowed,
            system.stable,
            [(f.path, hashlib.sha256(f.content.encode()).hexdigest()) for f in files],
            credential.fingerprint if credential else "",
            credential.credential_id if credential else "",
            ctx.binding.policy.permission_mode,
            blocked,
            gate_every_call,
            reviews,
            # A warm CLI is never another person's, nor on another runner.
            requester,
            host.connection.runner_id if host is not None else "",
        ),
    )


async def _runner_host(ctx: TurnContext, requester: str, login: str) -> Any:
    from api.services.harness.runner_host import runner_host_for

    host = await runner_host_for(ctx.req.db_mgr, ctx.session.tenant_org_id, requester, login)
    if host is None:
        raise HarnessUnavailableError(
            "harness_unavailable",
            "Your runner went offline: start it on your machine (Settings > Subscriptions & runners).",
        )
    return host


def launch_callback(ctx: TurnContext) -> Callable[[HarnessSpec, str], Awaitable[HarnessLaunch]]:
    async def launch(spec: HarnessSpec, prompt: str) -> HarnessLaunch:
        return await build_launch(ctx, spec, prompt)

    return launch


def thread_callback(ctx: TurnContext) -> Callable[[str, str], Awaitable[None]]:
    """Save the CLI's thread; how much of the conversation it saw is noted when the turn ends
    (``note_thread_seen``), since steering adds messages during the turn."""
    spec = ctx.binding.policy.harness

    attribution = ctx.binding.policy.attribution
    requester = attribution.requester_user_id or ctx.session.tenant_user_id

    async def remember(kind: str, thread_id: str) -> None:
        if spec is None:
            return
        key = thread_key(spec.kind, spec.host, requester)

        def keep(record: Any) -> None:
            metadata = record.metadata if isinstance(record.metadata, dict) else {}
            threads = dict(metadata.get(THREADS_KEY) or {})
            entry = threads.get(key)
            previous: dict[str, Any] = entry if isinstance(entry, dict) else {}
            seen = previous.get("seen", 0) if previous.get("id") == thread_id else 0
            threads[key] = {**previous, "id": thread_id, "seen": seen}
            metadata[THREADS_KEY] = threads
            record.metadata = metadata

        await ctx.req.store.mutate_session(ctx.session_id, ctx.session.tenant_org_id, keep)

    return remember


def note_thread_seen(record: Any, marker: dict[str, Any]) -> None:
    """The harness turn that ``marker`` describes ended: its thread has seen the whole
    conversation so far (the person's messages, steering, and its own answers)."""
    metadata = record.metadata if isinstance(record.metadata, dict) else {}
    key = thread_key(str(marker.get("kind")), str(marker.get("host")), str(marker.get("requester")))
    threads = dict(metadata.get(THREADS_KEY) or {})
    entry = threads.get(key)
    if isinstance(entry, dict) and entry.get("id"):
        turns = int(entry.get("turns") or 0) + 1
        threads[key] = {**entry, "seen": len(record.conversation_history), "turns": turns}
        metadata[THREADS_KEY] = threads


def credential_health_callback(ctx: TurnContext) -> Callable[[str, str | None], Awaitable[None]]:
    """Keep whether the provider refused the credential that paid (its owner and missions see
    it), and forget the refusal once a turn on it works."""

    async def record(credential_id: str, refusal: str | None) -> None:
        await HarnessCredentials(
            ctx.req.db_mgr, shared_credential_store(ctx.req.db_mgr)
        ).record_health(ctx.session.tenant_org_id, credential_id, refusal)

    return record


def quota_callback(ctx: TurnContext) -> Callable[[str | None, Any], Awaitable[None]]:
    """Keep the plan usage a CLI reported: on the subscription that paid, or, when the CLI
    signed in by itself, on the member's runner that ran it."""

    async def record(credential_id: str | None, quota: Any) -> None:
        org_id = ctx.session.tenant_org_id
        if credential_id:
            await HarnessCredentials(
                ctx.req.db_mgr, shared_credential_store(ctx.req.db_mgr)
            ).record_quota(org_id, credential_id, quota)
            return
        spec = ctx.binding.policy.harness
        if spec is None or spec.host != "runner":
            return
        attribution = ctx.binding.policy.attribution
        requester = attribution.requester_user_id or ctx.session.tenant_user_id
        runner = await online_runner(ctx.req.db_mgr, org_id, requester)
        if runner is not None:
            await record_runner_quota(ctx.req.db_mgr, org_id, runner.id, spec.kind, quota)

    return record
