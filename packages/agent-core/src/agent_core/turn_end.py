"""How a turn that did not end with the model's own answer closes the conversation.

A stopped turn keeps what the agent had said, with a sign that it was stopped, and a turn that
reached its cost limit says so: the next request then holds both, and the person is told what was
left undone.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from agent_core.leaked_calls import strip_leaked_calls
from agent_core.step_status import describe_step
from agent_core.truncation import is_dangling_tool_preface
from specifications.interfaces.llm import ChatMessage

STOPPED_NOTE = "[The person stopped this turn here. The work may be incomplete.]"
FAILED_NOTE = "[A failure cut this answer short.]"
COST_LIMIT_STATUS = "cost_limit"
# The text streamed so far is part of the answer: a retry of what follows does not discard it.
# Only the host reads this event.
ANSWER_KEPT = "answer_kept"


def stopped_message(partial_text: str) -> ChatMessage:
    """The entry that ends a stopped turn: the text being written, and that it was cut off."""
    text = strip_leaked_calls(partial_text).strip()
    return ChatMessage(role="assistant", content=f"{text}\n\n{STOPPED_NOTE}".strip())


def close_unstarted(conversation: list[ChatMessage], request: ChatMessage) -> None:
    """End ``conversation`` with a request nothing was done about, saying so. A turn stopped just as
    it began may have written either already."""
    asked = next((m for m in reversed(conversation) if m.role == "user"), None)
    if asked is None or request.turn is None or asked.turn != request.turn:
        conversation.append(request)
    if conversation[-1].role == "user":
        conversation.append(stopped_message(""))


def failed_message(partial_text: str) -> ChatMessage:
    """The text a failing turn was writing, which the person has read."""
    return ChatMessage(role="assistant", content=f"{partial_text}\n\n{FAILED_NOTE}")


def is_finished_answer(text: str, tool_calls: Mapping[int, Any]) -> bool:
    """Whether a reply is an answer to keep, not a step announced or cut short."""
    return bool(text.strip()) and not tool_calls and not is_dangling_tool_preface(text)


def cost_limit_message(
    limit_usd: float, spent_usd: float, said: str, tool_calls: Mapping[int, dict[str, Any]]
) -> str:
    """What the turn says when its cost limit stopped it before it had an answer."""
    lines = [said.strip()] if said.strip() else []
    left = (
        f" The next step was not run: {describe_step(dict(tool_calls)).rstrip('.… ')}."
        if tool_calls
        else ""
    )
    lines.append(
        f"**This turn stopped at its cost limit** (${spent_usd:.2f} spent, the limit is "
        f"${limit_usd:.2f}) before the work was finished.{left} What was done so far is kept. "
        "Send a message such as “continue” to go on in a new turn, which has the same limit, "
        "or ask an administrator to raise it."
    )
    return "\n\n".join(lines)
