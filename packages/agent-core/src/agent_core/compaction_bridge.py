"""The message a compaction leaves in place of the steps it removes.

It carries, each within a share of the model's window: the person's earlier words verbatim (their
messages, and their answers to the agent's questions and approval requests), the files they
attached, the skills in effect, and the summary. The checklist and the plan are not in it: they
change after it is written, and the turn's context note (``turn_context``) gives them as they are.
"""

from __future__ import annotations

import json
import re
from collections.abc import Sequence
from typing import Any

from agent_core.compaction_summary import CHECKPOINT_MARKER
from agent_core.notes import reminder
from agent_core.skill_blocks import SKILL_BUDGET_CHARS, skill_blocks
from agent_core.turn_context import attached_files
from specifications.interfaces.llm import (
    AUTOMATIC_TURN_OPEN,
    REMINDER_CLOSE,
    REMINDER_OPEN,
    STORED_ANSWER_OPEN,
    ChatMessage,
)

CHARS_PER_TOKEN = 4
# The bridge's share of the window, and its size on the largest ones.
_WINDOW_SHARE = 0.2
MAX_BRIDGE_CHARS = 160_000
_MIN_BRIDGE_CHARS = 4_000
# The person's words kept verbatim: about 20,000 tokens at most (after Codex), newest first. A
# constraint they gave at the start must outlive the summary of it.
EARLIER_REQUESTS_BUDGET_CHARS = 80_000
_MIN_KEPT_CHARS = 500
_MAX_FILES = 20

_EARLIER_HEADING = "Earlier messages from the person, verbatim (oldest first):"
_FILES_HEADING = "Files the person attached earlier:"
_OPENING = "[Compacted "
_BLOCK = re.compile(
    rf"{re.escape(REMINDER_OPEN)}\s*{re.escape(_OPENING)}[\s\S]*?{re.escape(REMINDER_CLOSE)}"
)

# Tools whose result is what the person decided: never pruned, and kept like their messages.
_DECISION_TOOLS = {
    "ask_question": "question",
    "request_approval": "description",
    "exit_plan_mode": "summary",
}
# How a gated call reports that the person refused it.
_REFUSED = "Denied by the user"
_ASKED_CHARS = 300
_STORED_ANSWER = f"{AUTOMATIC_TURN_OPEN}\n{STORED_ANSWER_OPEN}"


def is_decision(tool_name: str, content: str | None) -> bool:
    """Whether a tool result is the person's own answer or decision."""
    return tool_name in _DECISION_TOOLS or (content or "").startswith(_REFUSED)


def clip(text: str, limit: int) -> str:
    """``text`` within ``limit`` characters: its start and its end, saying what was cut."""
    if len(text) <= limit:
        return text
    note = f"\n[... {len(text) - limit:,} characters or more cut here ...]\n"
    room = max(0, limit - len(note))
    head = room * 2 // 3
    return f"{text[:head]}{note}{text[len(text) - (room - head) :]}"


def compacted_blocks(text: str) -> list[str]:
    """The bridges of earlier compactions in ``text`` (older versions merged them into the
    message after them)."""
    return _BLOCK.findall(text)


def without_compacted_blocks(text: str) -> str:
    return _BLOCK.sub("", text)


def _quote(text: str) -> str:
    return "\n".join(f"> {line}" if line else ">" for line in text.split("\n"))


def _quoted(bridge: str) -> list[str]:
    """The messages an earlier bridge kept: runs of ``>`` lines, a blank line between two."""
    if _EARLIER_HEADING not in bridge:
        return []
    messages: list[list[str]] = [[]]
    for line in bridge.split(_EARLIER_HEADING, 1)[1].lstrip("\n").split("\n"):
        if line.startswith(">"):
            messages[-1].append(line[1:].removeprefix(" "))
        elif line:
            break
        elif messages[-1]:
            messages.append([])
    return ["\n".join(lines) for lines in messages if lines]


def _calls(messages: Sequence[ChatMessage]) -> dict[str, tuple[str, str]]:
    """Call id -> (tool, raw arguments)."""
    found: dict[str, tuple[str, str]] = {}
    for message in messages:
        for call in message.tool_calls or []:
            function = call.get("function") or {}
            found[str(call.get("id"))] = (
                str(function.get("name") or ""),
                str(function.get("arguments") or ""),
            )
    return found


def _asked(name: str, arguments: str) -> str:
    try:
        parsed: Any = json.loads(arguments)
    except ValueError:
        parsed = {}
    key = _DECISION_TOOLS.get(name, "")
    subject = str(parsed.get(key) or "") if isinstance(parsed, dict) else ""
    return " ".join(subject.split())[:_ASKED_CHARS] or name


def _person_words(middle: Sequence[ChatMessage]) -> list[str]:
    """What the person wrote and decided in ``middle``, oldest first, earlier bridges included."""
    calls = _calls(middle)
    texts: list[str] = []
    for message in middle:
        content = message.content or ""
        if message.role == "tool":
            name, arguments = calls.get(message.tool_call_id or "", ("", ""))
            if is_decision(name, content):
                texts.append(f"[Decision asked: {_asked(name, arguments)}]\n{content}")
        elif message.role == "user":
            for bridge in compacted_blocks(content):
                # Only the request it was made during stands before a bridge: that one is newer.
                texts = [*_quoted(bridge), *texts]
            own = without_compacted_blocks(content).strip("\n")
            if own.startswith(_STORED_ANSWER):
                own = own.removeprefix(f"{AUTOMATIC_TURN_OPEN}\n").removesuffix(REMINDER_CLOSE)
                texts.append(own.strip("\n"))
            elif own.strip() and not own.startswith(REMINDER_OPEN):
                texts.append(own)
    return texts


def _within(texts: Sequence[str], budget: int) -> list[str]:
    """``texts`` within ``budget``, oldest first. Each, from the newest, takes at most a quarter
    of what is left (cut when longer), so no long one costs the older ones their place."""
    kept: list[str] = []
    left = budget
    for text in reversed(texts):
        if left < _MIN_KEPT_CHARS:
            break
        kept.append(clip(text, min(left, max(_MIN_KEPT_CHARS, left // 4))))
        left -= len(kept[-1])
    return list(reversed(kept))


def build_bridge(
    middle: Sequence[ChatMessage], summary: str | None, window_tokens: int
) -> ChatMessage:
    """The reminder that stands for ``middle``. A user-role message, not a system one: providers
    that hoist system messages into the system prompt would lose where it sits."""
    room = int(window_tokens * CHARS_PER_TOKEN * _WINDOW_SHARE)
    total = max(_MIN_BRIDGE_CHARS, min(MAX_BRIDGE_CHARS, room))
    parts = [
        f"{_OPENING}{len(middle)} intermediate conversational turns "
        "to respect context window boundaries.]"
    ]
    words = _within(_person_words(middle), min(EARLIER_REQUESTS_BUDGET_CHARS, total // 2))
    if words:
        parts.append(f"{_EARLIER_HEADING}\n" + "\n\n".join(_quote(text) for text in words))
    if files := attached_files(middle)[-_MAX_FILES:]:
        parts.append(f"{_FILES_HEADING}\n" + "\n".join(files))
    skills = skill_blocks(
        [m.content or "" for m in middle], budget=min(SKILL_BUDGET_CHARS, total // 5)
    )
    if skills:
        parts.append(
            "Skill instructions in effect (loaded earlier in this session):\n"
            + "\n\n".join(reversed(list(skills.values())))
        )
    if summary:
        parts.append(f"{CHECKPOINT_MARKER}\n{clip(summary, total * 3 // 10)}")
    return reminder(parts)
