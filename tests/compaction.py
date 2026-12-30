"""One compaction of a transcript, as the turn's hygiene does it, without its thresholds."""

from __future__ import annotations

from agent_core.context import ContextManager, Summarizer

from specifications.interfaces.llm import ChatMessage


async def compacted(
    manager: ContextManager,
    messages: list[ChatMessage],
    summarize: Summarizer | None = None,
    recent_turns_to_preserve: int | None = None,
) -> list[ChatMessage]:
    compaction = await manager._compact(messages, summarize, recent_turns_to_preserve)
    return list(messages) if compaction is None else compaction.composed
