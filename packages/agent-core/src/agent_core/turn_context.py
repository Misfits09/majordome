"""What a turn is told beside the request: one note of the conversation, where the turn begins.

The note holds the state of the session as named parts (why this model, the repository's
instructions, recalled memories, the checklist, the agent's own plan, MCP server guidance). It is
a message like any other, stored and never rewritten, so each request starts with exactly what the
one before it sent. What changes later is said later: standing instructions put in effect during a
turn, or a plan that a later turn finds changed, are a new note at the end.

A part the conversation already holds in its present form is not repeated, so a long session does
not pay for the same instructions at every turn; pruning drops the copies a newer one replaced,
and a compaction, which removes the notes it covers, is followed by a fresh one.
"""

from __future__ import annotations

import dataclasses
import hashlib
import re
from collections.abc import Mapping, Sequence
from dataclasses import replace

from llm_gateway.reasoning import binds_reasoning, forget_reasoning_blocks

from agent_core.context_policy import format_attachment_manifest
from agent_core.notes import escape_tags, reminder
from agent_core.transcript import RecordingList
from specifications.interfaces.llm import (
    REMINDER_CLOSE,
    REMINDER_OPEN,
    AttachmentRef,
    ChatMessage,
    ToolDefinition,
    is_reminder,
    opens_turn,
)

LABEL = "[Turn context]"
_OPEN = f"{REMINDER_OPEN}\n{LABEL}"
_HEADING = re.compile(r"^\[Context: ([\w:./-]+)\]\n", re.MULTILINE)
_QUOTED_HEADING = re.compile(r"^\[(?=Context: )", re.MULTILINE)
# Every turn's own files: a later turn's do not replace them.
ATTACHMENTS = "attachments"
# State that can end: once it has, the conversation must not go on showing it as current.
CHECKLIST, PLAN, PROGRESS, REPOSITORY = "checklist", "plan", "progress", "repository"
# What was recalled for the session's owner alone, and for a turn someone else takes part in: the
# first leaves the conversation when the second begins.
OWN_MEMORIES, SHARED_MEMORIES = "memories", "shared_memories"
_STATE = (
    CHECKLIST,
    PLAN,
    PROGRESS,
    "workspace",
    "processes",
    "github",
    "connections",
    "environment",
    REPOSITORY,
    OWN_MEMORIES,
    SHARED_MEMORIES,
)
_ENDED = "(None now: disregard the earlier copy.)"


_FOLDER = "folder:"


def folder_part(folder: str) -> str:
    """The part of a subfolder's instructions. Its own, so that it never stands in for the
    repository's; a digest, since a folder's name may hold what a part's name cannot."""
    return f"{_FOLDER}{hashlib.sha256(folder.encode()).hexdigest()[:12]}"


def lasting(parts: Mapping[str, str]) -> dict[str, str]:
    """The instructions among ``parts``, to say again if a compaction removes them."""
    return {n: text for n, text in parts.items() if n == REPOSITORY or n.startswith(_FOLDER)}


def _clean(text: str) -> str:
    """A part's text as it is written: nothing in it reads as the end of the note or as a part."""
    return _QUOTED_HEADING.sub("[ ", escape_tags(text.strip()))


def is_context_note(message: ChatMessage) -> bool:
    return message.role == "user" and (message.content or "").startswith(_OPEN)


def parts_of(message: ChatMessage) -> dict[str, str]:
    """The named parts of a context note, as written."""
    if not is_context_note(message):
        return {}
    body = (message.content or "").removeprefix(_OPEN).removesuffix(REMINDER_CLOSE)
    pieces = _HEADING.split(body)
    return {name: text.strip() for name, text in zip(pieces[1::2], pieces[2::2], strict=True)}


def standing_parts(conversation: Sequence[ChatMessage]) -> dict[str, str]:
    """The latest copy of every part the conversation holds."""
    latest: dict[str, str] = {}
    for message in conversation:
        latest.update(parts_of(message))
    return latest


def context_note(
    parts: Mapping[str, str], conversation: Sequence[ChatMessage] = (), turn: int | None = None
) -> ChatMessage | None:
    """The note for what of ``parts`` the conversation does not hold yet; ``None`` for nothing.

    ``parts`` is the whole present state: what is no longer in it (a finished checklist, a variable
    that was unset, a deleted memory) has ended, and is said to have. Only the repository's
    instructions may be missing because nobody could read them: they ended when given empty.
    """
    held = standing_parts(conversation)
    new = {
        name: said
        for name, text in parts.items()
        if (said := _clean(text)) and (name == ATTACHMENTS or held.get(name) != said)
    }
    for name in _STATE:
        unknown = name == REPOSITORY and name not in parts
        if held.get(name, _ENDED) != _ENDED and not unknown and not parts.get(name, "").strip():
            new[name] = _ENDED
    return _render(new, turn)


def added_note(
    parts: Mapping[str, str], conversation: Sequence[ChatMessage] = (), turn: int | None = None
) -> ChatMessage | None:
    """Parts that came into effect during the turn. Each turn reads a subfolder's instructions
    anew: they are only said again once they changed."""
    held = standing_parts(conversation) if any(n.startswith(_FOLDER) for n in parts) else {}
    said = {name: _clean(text) for name, text in parts.items()}
    return _render(
        {n: t for n, t in said.items() if not n.startswith(_FOLDER) or held.get(n) != t}, turn
    )


def _render(parts: Mapping[str, str], turn: int | None) -> ChatMessage | None:
    shown = [f"[Context: {name}]\n{text}" for name, text in parts.items() if text]
    return reminder(["\n\n".join([LABEL, *shown])], turn) if shown else None


def without_superseded_parts(
    message: ChatMessage, later: Mapping[str, int], index: int
) -> ChatMessage:
    """``message`` (at ``index``) without the parts a later note says again; ``later`` is
    ``last_said``."""
    parts = parts_of(message)
    kept = {n: t for n, t in parts.items() if n == ATTACHMENTS or later.get(n, index) <= index}
    if len(kept) == len(parts):
        return message
    smaller = _render(kept, message.turn)
    said = smaller.content if smaller else f"{_OPEN}\n(Replaced by a later note.)\n{REMINDER_CLOSE}"
    return replace(message, content=said)


_OWN_MEMORIES_PART = re.compile(
    rf"^\[Context: {OWN_MEMORIES}\]\n.*?(?=^\[Context: |^{re.escape(REMINDER_CLOSE)}|\Z)",
    re.MULTILINE | re.DOTALL,
)


def withdraw_own_memories(conversation: list[ChatMessage]) -> None:
    """Take what was recalled for the session's owner alone out of every note: someone else now
    steers what the model answers. The one case where what was sent is not kept as it was."""
    changed = False
    for index, message in enumerate(conversation):
        if OWN_MEMORIES in parts_of(message):
            kept = _OWN_MEMORIES_PART.sub("", message.content or "")
            conversation[index] = replace(message, content=kept)
            changed = True
    if changed:
        forget_reasoning_blocks(conversation)


def last_said(conversation: Sequence[ChatMessage]) -> dict[str, int]:
    """Where each part was last given."""
    return {name: i for i, message in enumerate(conversation) for name in parts_of(message)}


_COMPACTED = "(Said again: the conversation above was compacted.)"
_IMAGES_OPEN = f"{REMINDER_OPEN}\n[Images opened]"


def after_compaction(
    parts: Mapping[str, str],
    conversation: Sequence[ChatMessage],
    turn: int | None = None,
    also: Sequence[str] = (),
) -> ChatMessage:
    """What a compaction removed of the notes, said again at the end of the conversation with
    ``also``, the notes that stand for the whole turn. Always a message: it is how a reader of the
    log knows which steps were rewritten (``load_reasoning``)."""
    note = context_note(parts, conversation, turn)
    given = parts_of(note) if note else {}
    shown = [f"[Context: {name}]\n{text}" for name, text in given.items()]
    return reminder(["\n\n".join([LABEL, _COMPACTED, *also, *shown])], turn)


def image_note(images: Sequence[AttachmentRef], turn: int | None = None) -> ChatMessage:
    """The images the agent opened in a step, as the message that shows them. The log keeps their
    paths, never their bytes."""
    listed = format_attachment_manifest(images)
    return replace(reminder([f"[Images opened]\n{listed}"], turn), attachments=list(images))


def _had_files(message: ChatMessage) -> bool:
    content = message.content or ""
    return content.startswith(_IMAGES_OPEN) or ATTACHMENTS in parts_of(message)


def end_attachments(conversation: list[ChatMessage]) -> None:
    """At the end of a turn its files leave the conversation: they are read again by path. The
    signed reasoning that followed them is no longer valid without them, so it leaves too."""
    carried = [index for index, message in enumerate(conversation) if message.attachments]
    for index in carried:
        conversation[index] = replace(conversation[index], attachments=None)
    if carried:
        forget_reasoning_blocks(conversation)


def load_reasoning(conversation: Sequence[ChatMessage]) -> None:
    """Drop from a conversation read from the log the signed reasoning that a provider would
    refuse: what came before a compaction, or before the end of a turn that had files, and all of
    a log without context notes (older versions rebuilt them at each request)."""
    valid_from = 0 if any(map(is_context_note, conversation)) else len(conversation)
    for index, message in enumerate(conversation):
        if is_context_note(message) and _COMPACTED in (message.content or ""):
            valid_from = index
        if _had_files(message):
            valid_from = next(
                (
                    later
                    for later in range(index + 1, len(conversation))
                    if opens_turn(conversation[later]) and conversation[later].turn != message.turn
                ),
                len(conversation),
            )
    forget_reasoning_blocks(conversation[:valid_from])


def keep_reasoning_valid(
    conversation: list[ChatMessage],
    model: str,
    system: Sequence[ChatMessage],
    tools: Sequence[ToolDefinition],
) -> None:
    """Drop the signed reasoning when the model, its system prompt or its tools are not those of
    the previous request: a provider ties each block to all three."""
    if not isinstance(conversation, RecordingList) or not binds_reasoning(model):
        return
    sent = hashlib.sha256(
        repr((model, [m.content for m in system], [dataclasses.astuple(t) for t in tools])).encode()
    ).hexdigest()
    if conversation.sent_with not in (None, sent):
        forget_reasoning_blocks(conversation)
    conversation.sent_with = sent


# A file line of ``context_policy.format_attachment_manifest``, in a note or in a compaction.
_FILE_LINE = re.compile(r"^- .+ \(.*[\d,]+ bytes, path: .+\)$", re.MULTILINE)


def attached_files(messages: Sequence[ChatMessage]) -> list[str]:
    """The files the person attached in ``messages``, one line each with its path."""
    found = (
        line for m in messages if is_reminder(m) for line in _FILE_LINE.findall(m.content or "")
    )
    return list(dict.fromkeys(found))
