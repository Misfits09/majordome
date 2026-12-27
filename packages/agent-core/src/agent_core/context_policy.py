"""How a request is laid out so that a provider's prompt cache covers the conversation.

A request is the stable system prompt, the tools and the conversation, which only grows: what is
sent at one step starts with exactly what was sent at the step before (see ``turn_context`` and
``notes`` for what the platform itself says, stored like the rest). Only pruning and compaction
rewrite it, on purpose and rarely, and what they invalidate is dropped with them.

- The person's attachments stay on the message they came with for the whole turn, and are listed
  with their paths in the turn's note, so later turns can open them again.
- An image opened with ``view_image`` joins the conversation after the result that announced it.
- Two rolling breakpoints mark the end of the previous request and of this one.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import replace

from specifications.interfaces.llm import AttachmentRef, ChatMessage, opens_turn

__all__ = [
    "NOT_IN_WORKSPACE",
    "find_turn_user_index",
    "format_attachment_manifest",
    "with_cache_breakpoints",
]


# What the model reads in place of the path of a file the sandbox refused.
NOT_IN_WORKSPACE = "not copied into the workspace: ask the person to attach it again"


def format_attachment_manifest(attachments: Sequence[AttachmentRef]) -> str:
    """Lightweight descriptor manifest so the model knows what was attached without dumping full contents."""
    if not attachments:
        return ""
    lines = [f"Attached files ({len(attachments)}):"]
    for att in attachments:
        where = f"path: {att.workspace_path}" if att.workspace_path else NOT_IN_WORKSPACE
        lines.append(f"- {att.name} ({att.mime}, {att.size:,} bytes, {where})")
    lines.append(
        "Read a file with file_read, and look at an image again with view_image, by its path."
    )
    return "\n".join(lines)


def find_turn_user_index(messages: Sequence[ChatMessage]) -> int:
    """Index of the message that opened this turn: the person's, or the platform's own opener
    of an automatic turn. Other engine reminders are skipped."""
    for idx in range(len(messages) - 1, -1, -1):
        if opens_turn(messages[idx]):
            return idx
    return len(messages) - 1 if messages else -1


def _marked(messages: list[ChatMessage], end: int) -> list[ChatMessage]:
    """``messages`` with a breakpoint on the last one before ``end`` that can carry it."""
    for index in range(end - 1, -1, -1):
        message = messages[index]
        if message.role in ("user", "tool") and message.content:
            return [*messages[:index], replace(message, cacheable=True), *messages[index + 1 :]]
    return messages


def with_cache_breakpoints(messages: list[ChatMessage]) -> list[ChatMessage]:
    """``messages`` with prompt-cache breakpoints at the end, and where the previous request ended.

    That is just before the latest reply: every reply answers a request that ended there, in this
    turn or the one before. A provider looks back only some twenty blocks from a breakpoint for
    what it has cached, so after a step of many parallel calls, or a turn's answer, the second
    mark is what finds it. For providers that take explicit markers; the others ignore them.
    """
    replies = [index for index, message in enumerate(messages) if message.role == "assistant"]
    marked = _marked(messages, len(messages))
    return _marked(marked, replies[-1]) if replies else marked
