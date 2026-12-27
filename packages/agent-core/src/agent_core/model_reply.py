"""One reply of a model, folded from its stream: for the turn's own loop and a subagent's alike."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from llm_gateway.reasoning import merge_reasoning_blocks

from agent_core.leaked_calls import LeakFilter
from agent_core.reasoning_guard import (
    StepReasoningOverrunError,
    detect_repetition_loop,
    reasoning_tokens_estimate,
)
from agent_core.retry_policy import ProviderHealth, execute_stream_with_retry
from specifications.interfaces.agent import AgentEvent
from specifications.interfaces.llm import (
    CONTEXT_WINDOW_EXCEEDED,
    ChatMessage,
    ContextWindowExceededError,
    LLMGatewayProtocol,
    ModelExecutionError,
    ModelRequest,
    StreamChunk,
)

# Shows a piece of a reply as it comes (the text may be empty: withheld as call markup).
Show = Callable[[str], Awaitable[None]]


@dataclass
class ModelReply:
    """What one model call produced, reasoning included (some providers need it back)."""

    text: str
    tool_calls: dict[int, dict[str, Any]]
    reasoning: str = ""
    reasoning_blocks: list[dict[str, Any]] = field(default_factory=list)
    finish_reason: str | None = None
    cost_usd: float = 0.0
    # The note a step that reasoned past its limit was asked again with: part of the conversation
    # the reply follows.
    asked_with: ChatMessage | None = None


class ReplyCollector:
    """Folds one model stream into a reply, showing reasoning and answer text as they come."""

    def __init__(
        self, show_reasoning: Show, show_text: Show, reasoning_limit_tokens: int = 0
    ) -> None:
        self._show_reasoning = show_reasoning
        self._show_text = show_text
        self._reasoning_limit_tokens = reasoning_limit_tokens
        self._leak_filter = LeakFilter()
        self.started_at = time.monotonic()
        self.text = ""
        self.reasoning = ""
        self.reasoning_blocks: list[dict[str, Any]] = []
        self.tool_calls: dict[int, dict[str, Any]] = {}
        self.reported_usage: dict[str, int] | None = None
        self.reported_cost: float | None = None
        self.finish_reason: str | None = None
        self.reasoning_refused = False

    async def feed(self, chunk: StreamChunk) -> None:
        if chunk.error:
            if chunk.finish_reason == CONTEXT_WINDOW_EXCEEDED:
                raise ContextWindowExceededError(chunk.error)
            raise ModelExecutionError(chunk.error, chunk.refusal, chunk.retry_after)
        if chunk.token_usage:
            self.reported_usage = chunk.token_usage
            self.reported_cost = chunk.cost_usd
        if chunk.finish_reason:
            self.finish_reason = chunk.finish_reason
        self.reasoning_refused |= chunk.reasoning_refused
        if chunk.reasoning_blocks:
            merge_reasoning_blocks(self.reasoning_blocks, chunk.reasoning_blocks)
        if chunk.reasoning_delta:
            self.reasoning += chunk.reasoning_delta
            await self._show_reasoning(chunk.reasoning_delta)
            self._check_reasoning_limit()
        if chunk.text_delta:
            self.text += chunk.text_delta
            await self._show_text(self._leak_filter.feed(chunk.text_delta))
            await asyncio.sleep(0)  # shown now, and a Stop is heard, however fast the stream
        if chunk.tool_call_delta:
            self._add_tool_call_delta(chunk.tool_call_delta)

    async def finish(self) -> None:
        """Show what was held back in case it became call markup, and did not."""
        await self._show_text(self._leak_filter.finish())

    def _check_reasoning_limit(self) -> None:
        acting = bool(self.text or self.tool_calls)
        if acting or not self._reasoning_limit_tokens:
            return
        if reasoning_tokens_estimate(self.reasoning) > self._reasoning_limit_tokens:
            raise StepReasoningOverrunError(self, reason="token_limit")
        if detect_repetition_loop(self.reasoning):
            raise StepReasoningOverrunError(self, reason="repetition_loop")

    def _add_tool_call_delta(self, delta: dict[str, Any]) -> None:
        index = delta.get("index", 0)
        call = self.tool_calls.setdefault(
            index, {"id": delta.get("id"), "name": "", "arguments": ""}
        )
        function = delta.get("function") or {}
        if function.get("name"):
            call["name"] = function["name"]
        if function.get("arguments"):
            call["arguments"] += function["arguments"]

    def produced_text(self) -> str:
        """Everything the model wrote, tool-call arguments included: all of it is billed."""
        arguments = "".join(call["arguments"] for call in self.tool_calls.values())
        return self.text + self.reasoning + arguments

    def reply(self, cost_usd: float = 0.0) -> ModelReply:
        return ModelReply(
            self.text,
            self.tool_calls,
            self.reasoning,
            self.reasoning_blocks,
            self.finish_reason,
            cost_usd=cost_usd,
        )


async def stream_reply(
    gateway: LLMGatewayProtocol,
    request: ModelRequest,
    collector: Callable[[], ReplyCollector],
    *,
    session_id: str,
    event_queue: asyncio.Queue[AgentEvent | None] | None = None,
    health: ProviderHealth | None = None,
    stopped: Callable[[], Awaitable[bool]] | None = None,
) -> tuple[ReplyCollector, str]:
    """Stream the reply to ``request``, retried and failed over (see retry_policy.py), each
    attempt into a new ``collector``; also returns the model that answered."""
    reply, model = await execute_stream_with_retry(
        gateway=gateway,
        request=request,
        collector_factory=collector,
        feed_chunk=lambda into, chunk: into.feed(chunk),
        session_id=session_id,
        event_queue=event_queue,
        health=health,
        stopped=stopped,
    )
    await reply.finish()
    return reply, model
