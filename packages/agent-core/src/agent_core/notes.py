"""What the engine says to the model during a turn, as messages of the conversation.

Budget notices, checklist reminders, the "you wrote a tool call as text" notice and the final
synthesis instructions are user-role ``<system-reminder>`` messages. They are never ``system``
messages: providers whose translation moves every system message into the system prompt (LiteLLM
does so for Anthropic- and Gemini-style APIs) would turn "do not call any more tools" into a
standing rule.

A note stays where it was said, for the rest of the conversation. Rendered on one request and left
out of the next, it changed what the model had read before its answer: the provider's cache ended
there, and a signed reasoning block, which is only valid after the exact conversation that led to
it, was refused. The person's words can never pose as one: the tag is escaped in them.
"""

from __future__ import annotations

import re
from collections.abc import Sequence

from specifications.interfaces.llm import (
    AUTOMATIC_TURN_OPEN,
    REMINDER_CLOSE,
    REMINDER_OPEN,
    ChatMessage,
)

_TAG = re.compile(r"<(/?)(?=system-reminder\b)", re.IGNORECASE)


def escape_tags(text: str) -> str:
    """``text`` with any reminder tag in it made plain text: ``<\\/system-reminder>``."""
    return _TAG.sub(r"<\\\1", text)


def render_notes(notes: Sequence[str]) -> str:
    """The notes as one reminder; nothing quoted in them (a file, a message) can close it early."""
    body = "\n\n".join(escape_tags(note.strip()) for note in notes if note.strip())
    return f"{REMINDER_OPEN}\n{body}\n{REMINDER_CLOSE}"


def reminder(notes: Sequence[str], turn: int | None = None) -> ChatMessage:
    """The notes as a message of the conversation, logged for ``turn``."""
    return ChatMessage(role="user", content=render_notes(notes), turn=turn)


def automatic_turn_prompt(text: str) -> ChatMessage:
    """The stored opener of a turn the platform started (resume, continuation, wake).

    It is said once, where the turn begins: as the newest message on each step it read as a
    fresh instruction, and models restarted the same first step over and over. It is what the
    turn is about, so a compaction keeps it whole, but it is never quoted as the person's words.
    """
    return ChatMessage(
        role="user",
        content=f"{AUTOMATIC_TURN_OPEN}\n{escape_tags(text.strip())}\n{REMINDER_CLOSE}",
    )


def is_engine_note(message: ChatMessage) -> bool:
    """Whether a stored message is a control notice an earlier version wrote into the history."""
    return message.role == "system"


def without_engine_notes(messages: Sequence[ChatMessage]) -> list[ChatMessage]:
    """The conversation without the ``system`` notices older transcripts stored mid-history."""
    return [message for message in messages if not is_engine_note(message)]
