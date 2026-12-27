"""What a model call used and cost, and the figures published about it."""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass
from typing import Any

from llm_gateway.pricing import estimate_cost_usd
from llm_gateway.tokens import estimated_usage, request_tokens

from agent_core.context import ContextManager, ExecutionContext, current_execution_ctx
from agent_core.model_reply import ReplyCollector
from specifications.interfaces.agent import AgentEvent
from specifications.interfaces.llm import (
    ChatMessage,
    LLMGatewayProtocol,
    ModelRequest,
    ToolDefinition,
)

_MAX_CACHED_OVERHEADS = 64


@dataclass(frozen=True)
class CallUsage:
    """One call's tokens and cost, as the provider reported them or else estimated."""

    model: str
    prompt_tokens: int
    completion_tokens: int
    cache_read_tokens: int
    cache_creation_tokens: int
    cost_usd: float

    def tokens(self) -> dict[str, int]:
        return {
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
            "cache_read_tokens": self.cache_read_tokens,
            "cache_creation_tokens": self.cache_creation_tokens,
        }


def usage_of(reply: ReplyCollector, model: str, request: ModelRequest) -> CallUsage:
    """What ``model`` used to answer ``request``."""
    reported = reply.reported_usage
    if reported:
        prompt = int(reported.get("prompt_tokens") or 0)
        completion = int(reported.get("completion_tokens") or 0)
        cache_read = int(reported.get("cache_read_tokens") or 0)
        cache_creation = int(reported.get("cache_creation_tokens") or 0)
    else:
        prompt, completion = estimated_usage(
            model, request.messages, request.tools or [], reply.produced_text()
        )
        cache_read = cache_creation = 0
    cost = reply.reported_cost
    if cost is None:
        cost = estimate_cost_usd(model, prompt, completion, cache_read, cache_creation)
    return CallUsage(model, prompt, completion, cache_read, cache_creation, cost)


async def book_usage(gateway: LLMGatewayProtocol, usage: CallUsage) -> None:
    """Write a call to the ledger of its organization and member, unless the gateway did."""
    if not hasattr(gateway, "record_usage") or getattr(gateway, "records_usage", False):
        return
    ctx = current_execution_ctx.get()
    await gateway.record_usage(
        tenant_org_id=ctx.tenant_org_id if ctx else "default_org",
        tenant_user_id=ctx.tenant_user_id if ctx else "dev_user",
        model=usage.model,
        **usage.tokens(),
    )


class UsageAccountant:
    """Accounts for the calls of the turn's own loop."""

    def __init__(self, gateway: LLMGatewayProtocol, context_manager: ContextManager) -> None:
        self._gateway = gateway
        self._context_manager = context_manager
        self._overheads: dict[tuple[str, int, tuple[str, ...]], dict[str, int]] = {}

    async def report(
        self,
        reply: ReplyCollector,
        model: str,
        request: ModelRequest,
        exec_ctx: ExecutionContext,
        event_queue: asyncio.Queue[AgentEvent | None],
        finish_reason: str | None = None,
    ) -> float:
        """Record one call's usage in the ledger and publish its ``model_usage`` event."""
        usage = usage_of(reply, model, request)
        if reply.reported_usage:
            exec_ctx.measured_prompt_tokens = usage.prompt_tokens
        try:
            await book_usage(self._gateway, usage)
        except Exception:
            # Telemetry logging failure should not fail agent execution
            pass

        # Internal per-turn telemetry for cost attribution: the turn handler
        # folds these into the trace's `tokens` object. It is never published to the event
        # bus, so it adds no WebSocket frame.
        await event_queue.put(
            AgentEvent(
                event_type="model_usage",
                session_id=exec_ctx.session_id,
                payload={
                    "model": model,
                    "role": "react",
                    **usage.tokens(),
                    "cost_usd": usage.cost_usd,
                    "finish_reason": finish_reason or reply.finish_reason or "stop",
                    "duration_ms": int((time.monotonic() - reply.started_at) * 1000),
                    "reasoning_chars": len(reply.reasoning),
                    "reasoning_refused": reply.reasoning_refused,
                    **self.overhead(model, request.messages, request.tools or []),
                    **self._window(model, exec_ctx),
                },
            )
        )
        return usage.cost_usd

    def overhead(
        self, model: str, messages: list[ChatMessage], tools: list[ToolDefinition]
    ) -> dict[str, int]:
        """What every request of the turn pays before the conversation, and what it is made of.

        ``overhead_tokens`` is the system prompt plus the tool definitions; the parts say which
        of the two to shrink. Counted once per distinct prompt and tool set, since tokenizing 80
        schemas on every step would cost more than the figure is worth.
        """
        system = [m for m in messages if m.role == "system"]
        key = (model, sum(len(m.content or "") for m in system), tuple(t.name for t in tools))
        cached = self._overheads.get(key)
        if cached is None:
            cached = {
                "overhead_system_tokens": request_tokens(model, system, []),
                "overhead_tool_tokens": request_tokens(model, [], tools),
                "overhead_tools_sent": len(tools),
            }
            cached["overhead_tokens"] = request_tokens(model, system, tools)
            if len(self._overheads) > _MAX_CACHED_OVERHEADS:
                self._overheads.clear()
            self._overheads[key] = cached
        return cached

    def _window(self, model: str, exec_ctx: ExecutionContext) -> dict[str, Any]:
        """The window the context hygiene works against for this model, and where it came from."""
        limit = self._context_manager.resolve_context_limit(
            model, exec_ctx.policy.generation.context_windows
        )
        return {"context_window": limit.tokens, "context_window_source": limit.source}
