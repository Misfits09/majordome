"""What the context note of a turn says: the session's present state, as named parts.

See ``turn_context`` for the note itself, and why a part is only said again once it changed.
"""

from __future__ import annotations

from collections.abc import Sequence

from agent_core.checklist import checklist_note
from agent_core.context import ExecutionContext
from agent_core.context_policy import format_attachment_manifest
from agent_core.guidance import render_note
from agent_core.standing import (
    changed_skills,
    changed_skills_note,
    render_skills,
    skills_missing_from,
)
from agent_core.turn_context import ATTACHMENTS, CHECKLIST, PLAN, PROGRESS, REPOSITORY, folder_part
from specifications.interfaces.agent import ServerGuidance, SystemPrompt
from specifications.interfaces.llm import AttachmentRef, ChatMessage

WorkingMemory = tuple[str | None, str | None]
WORKING_MEMORY_CHARS = 12_000
_FILES = (
    (PLAN, "Working Plan (.majordome/PLAN.md)"),
    (PROGRESS, "Progress (.majordome/PROGRESS.md)"),
)


def prompt_parts(prompt: SystemPrompt | None) -> dict[str, str]:
    """The per-turn half of the system prompt, by part when the host gave it by part."""
    if prompt is None:
        return {}
    return dict(prompt.context) if prompt.context else {"session": prompt.dynamic}


def working_memory_parts(files: WorkingMemory) -> dict[str, str]:
    """The agent's own plan and progress files, as they are now."""
    return {
        name: f"{title}:\n{text.strip()[:WORKING_MEMORY_CHARS]}"
        for (name, title), text in zip(_FILES, files, strict=True)
        if text and text.strip()
    }


def guidance_parts(entries: Sequence[ServerGuidance]) -> dict[str, str]:
    """One part per MCP server, so that another server's guidance does not repeat it."""
    return {f"guidance:{entry.server}": render_note([entry]) for entry in entries}


def standing_parts_of(
    ctx: ExecutionContext | None, conversation: Sequence[ChatMessage]
) -> dict[str, str]:
    """The instructions in effect, rendered from the session's state: the guidance of MCP servers
    and what the agent has to know of its skills."""
    if ctx is None:
        return {}
    guidance = [
        ctx.guidance_by_server[server]
        for server in ctx.guidance_in_effect
        if server in ctx.guidance_by_server
    ]
    # A skill lives in the conversation (the ``execute_skill`` result, carried on by compaction);
    # the note only gives those it lacks, and says which were edited since they were read.
    missing = skills_missing_from(ctx.skill_texts, [m.content or "" for m in conversation])
    return {
        **guidance_parts(guidance),
        "skills": render_skills(missing) if missing else "",
        "skills_changed": changed_skills_note(changed_skills(ctx.policy.skills)),
    }


def attachment_parts(attachments: Sequence[AttachmentRef]) -> dict[str, str]:
    manifest = format_attachment_manifest(attachments)
    return {ATTACHMENTS: manifest} if manifest else {}


def present_state(
    fixed: dict[str, str],
    ctx: ExecutionContext | None,
    files: WorkingMemory,
    conversation: Sequence[ChatMessage],
) -> dict[str, str]:
    """Every part as it is now. ``fixed`` is what the turn started with; the checklist, the plan
    files, guidance and skills may have changed since."""
    parts = {**fixed, **standing_parts_of(ctx, conversation), **working_memory_parts(files)}
    if ctx is not None and ctx.checklist is not None:
        parts[CHECKLIST] = checklist_note(ctx.checklist)
    return parts


def take_pending(ctx: ExecutionContext | None) -> dict[str, str]:
    """What the agent put in effect during its last step (MCP guidance, the instructions of a
    repository it cloned), to be said now; later turns find it said."""
    if ctx is None or not (ctx.guidance_pending or ctx.standing_pending or ctx.folders_pending):
        return {}
    parts = guidance_parts(ctx.guidance_pending)
    if ctx.standing_pending:
        parts[REPOSITORY] = "\n\n".join(ctx.standing_pending)
    parts.update({folder_part(folder): text for folder, text in ctx.folders_pending.items()})
    ctx.guidance_pending, ctx.standing_pending, ctx.folders_pending = [], [], {}
    return parts
