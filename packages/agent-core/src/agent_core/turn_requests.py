"""What a turn sends to the model, and the figures it publishes about it.

A request is the session-stable prompt and the conversation, which only grows at its end; pruning
and compaction, applied here when the window asks for it, are what rewrites it.
"""

from __future__ import annotations

import os
from dataclasses import replace
from typing import Any

from llm_gateway.tokens import request_tokens

from agent_core.context import CompactionResult, ContextManager
from agent_core.context_parts import WorkingMemory, present_state
from agent_core.context_policy import with_cache_breakpoints
from agent_core.conversations import ConversationCache
from agent_core.long_messages import as_read
from agent_core.model_reply import ModelReply, ReplyCollector, stream_reply
from agent_core.reasoning_guard import StepReasoningOverrunError, decisive_request
from agent_core.summarizer import model_summarizer
from agent_core.tool_selection import ToolSelector
from agent_core.tools.registry import ToolRegistry
from agent_core.transcript import RecordingList
from agent_core.turn_context import (
    OWN_MEMORIES,
    after_compaction,
    keep_reasoning_valid,
    withdraw_own_memories,
)
from agent_core.turn_run import OrchestratorState, TurnRun
from agent_core.usage_accounting import UsageAccountant
from specifications.interfaces.agent import GenerationParams, SystemPrompt
from specifications.interfaces.llm import (
    ChatMessage,
    ContextWindowExceededError,
    LLMGatewayProtocol,
    ModelRequest,
)
from specifications.interfaces.session import SessionFilesProtocol

MAX_WORKING_MEMORY_CHARS = 50_000


def seed_messages(parts: SystemPrompt | None, fallback_text: str | None) -> list[ChatMessage]:
    """The one leading system message of every request: the session-stable prompt.

    What changes from turn to turn is a note of the conversation instead (turn_context.py): a
    request is cached up to the first byte that differs, so placed before the history it
    would make the whole history uncacheable.
    """
    prompt = parts or SystemPrompt.from_text(fallback_text)
    if not prompt.stable:
        return []
    return [ChatMessage(role="system", content=prompt.stable, cacheable=True)]


def compaction_payload(result: CompactionResult) -> dict[str, Any]:
    """What ``context_compacted`` says, for a turn's own compaction and one asked for."""
    return {
        "tokens_before": result.tokens_before,
        "tokens_after": result.tokens_after,
        "compacted_messages_count": result.compacted_count,
        "summary": result.summary,
        "summary_status": result.summary_status or "legacy",
    }


class TurnRequests:
    """Composes and makes the model calls of the turns of this process."""

    def __init__(
        self,
        gateway: LLMGatewayProtocol,
        registry: ToolRegistry,
        context_manager: ContextManager,
        conversations: ConversationCache,
        tools: ToolSelector,
    ) -> None:
        self._gateway = gateway
        self._registry = registry
        self._context_manager = context_manager
        self._conversations = conversations
        self._tools = tools
        self._usage = UsageAccountant(gateway, context_manager)
        self.fallback_models: list[str] = [
            m.strip()
            for m in (os.getenv("MAJORDOME_FALLBACK_MODELS") or "").split(",")
            if m.strip()
        ]

    async def as_read(
        self,
        text: str,
        session_id: str,
        model: str,
        generation: GenerationParams,
        session_files: SessionFilesProtocol | None,
    ) -> str:
        """What the person wrote, as the conversation keeps it (see long_messages.py)."""
        return await as_read(
            text,
            session_id,
            self._context_manager.figures(model, generation)["context_limit"],
            getattr(self._registry, "driver", None),
            session_files,
        )

    # --- the model call --------------------------------------------------------------------

    async def ask(
        self, run: TurnRun, *, force_compaction: bool = False, tool_choice: str | None = None
    ) -> ModelReply:
        """Say what is waiting to be said, and stream the model's reply to the conversation."""
        run.say_notes()
        messages = await self.prepare(run, force_compaction=force_compaction)
        request = self._request(run, with_cache_breakpoints(messages), tool_choice)
        try:
            return await self._stream(run, request)
        except ContextWindowExceededError as err:
            if not force_compaction:
                raise
            raise ContextWindowExceededError(
                f"The conversation does not fit the context window of {run.react_model}: refused "
                f"at about {run.refused_at:,} tokens, and still at {self.estimated_tokens(run):,} "
                "once compacted. Choose a model with a larger window and send your message "
                f"again. ({err})"
            ) from err

    def _request(
        self, run: TurnRun, messages: list[ChatMessage], tool_choice: str | None
    ) -> ModelRequest:
        generation = run.exec_ctx.policy.generation
        return ModelRequest(
            model=run.react_model,
            messages=messages,
            tools=self._tools.for_request(run.whitelisted_tools),
            # Organization fail-over models first, then the deployment-wide ones.
            fallback_models=[*generation.fallback_models, *self.fallback_models],
            tool_choice=tool_choice,
            # The same on every step: a provider reads its cache of the messages only then.
            thinking_budget_tokens=generation.thinking_budget_tokens,
            reasoning_effort=generation.reasoning_effort,
            # None leaves the provider's own (GenerationParams: a reasoning model by default).
            temperature=generation.temperature,
            max_tokens=generation.max_tokens,
            # Model data governance: every request this turn makes carries
            # the org's zero-retention/region requirement.
            zero_retention=run.exec_ctx.zero_retention,
            region=run.exec_ctx.region,
        )

    async def _stream(self, run: TurnRun, request: ModelRequest) -> ModelReply:
        generation = run.exec_ctx.policy.generation
        budget = generation.thinking_budget_tokens
        limit = generation.reasoning_step_limit_tokens
        if limit > 0 and budget and limit <= budget:
            limit = budget + 2048
        asked_with: ChatMessage | None = None
        try:
            stream, model = await self._stream_once(run, request, limit)
        except StepReasoningOverrunError as overrun:
            aborted = overrun.collector
            assert isinstance(aborted, ReplyCollector)
            await self._usage.report(
                aborted,
                request.model,
                request,
                run.exec_ctx,
                run.event_queue,
                finish_reason="reasoning_limit",
            )
            await self._announce_decision_retry(run, limit)
            decisive = decisive_request(
                request,
                openrouter=request.model.startswith("openrouter/"),
                partial_reasoning=aborted.reasoning,
            )
            asked_with = replace(decisive.messages[-1], turn=run.number)
            request = decisive
            stream, model = await self._stream_once(run, request, 0)
        cost = await self._usage.report(stream, model, request, run.exec_ctx, run.event_queue)
        run.exec_ctx.partial_reply = None
        return replace(stream.reply(cost_usd=cost), asked_with=asked_with)

    async def _stream_once(
        self, run: TurnRun, request: ModelRequest, reasoning_limit_tokens: int
    ) -> tuple[ReplyCollector, str]:
        def collector() -> ReplyCollector:
            reply = ReplyCollector(run.show_reasoning, run.show_answer_text, reasoning_limit_tokens)
            # Within reach of the turn: a Stop or a failure in the middle of the reply leaves what
            # the person has read in the conversation.
            run.exec_ctx.partial_reply = lambda: reply.text
            return reply

        return await stream_reply(
            self._gateway,
            request,
            collector,
            session_id=run.session_id,
            event_queue=run.event_queue,
            health=run.exec_ctx.provider_health,
        )

    @staticmethod
    async def _announce_decision_retry(run: TurnRun, limit: int) -> None:
        await run.show_reasoning(
            f"\n[Reasoned past {limit:,} tokens without acting: asking again with "
            "reasoning off so the step decides.]\n"
        )

    # --- the conversation it carries -------------------------------------------------------

    async def prepare(self, run: TurnRun, *, force_compaction: bool = False) -> list[ChatMessage]:
        """The messages of the next request, compacted by a model's summary when needed."""
        exec_ctx, conversation = run.exec_ctx, run.conversation
        if exec_ctx.others_spoke:
            run.context_parts.pop(OWN_MEMORIES, None)
            withdraw_own_memories(conversation)
        messages = [*run.seed_messages, *conversation]
        tools = self._tools.for_request(run.whitelisted_tools)
        generation = exec_ctx.policy.generation
        targets = [generation.context_target_tokens, run.observed_window]
        if isinstance(conversation, RecordingList) and conversation.pending:
            await self._conversations.flush(run.session_id, run.org_id, conversation)

        cleaned = await self._context_manager.enforce_hygiene_async(
            run.react_model,
            messages,
            # The turn's own model: any other would read the whole conversation uncached.
            summarize=model_summarizer(self._gateway, run.react_model, tools),
            tools=tools,
            measured_tokens=exec_ctx.measured_prompt_tokens,
            overrides=generation.context_windows,
            step=run.step,
            last_compaction_step=run.last_compaction_step,
            force_compaction=force_compaction,
            target_tokens=min((t for t in targets if t > 0), default=0),
            reserve_tokens=generation.max_tokens or 0,
        )
        if cleaned != messages:
            exec_ctx.measured_prompt_tokens = 0  # measured before compaction
            del conversation[:]
            conversation.extend(cleaned[len(run.seed_messages) :])
            if cleaned.compacted:
                run.last_compaction_step = run.step
                await self._record_compaction(run, cleaned)
                await self._say_again(run)
        keep_reasoning_valid(conversation, run.react_model, run.seed_messages, tools)
        return [*run.seed_messages, *conversation]

    async def _record_compaction(self, run: TurnRun, result: CompactionResult) -> None:
        await self._conversations.record_checkpoint(
            run.session_id, run.org_id, result, run.conversation
        )
        await run.emit("context_compacted", compaction_payload(result))

    async def _say_again(self, run: TurnRun) -> None:
        """Say at the end of a compacted conversation what the compaction removed of the turn's
        notes, as things are now."""
        parts = await self.present_state(run)
        run.conversation.append(
            after_compaction(parts, run.conversation, run.number, run.sticky_notes)
        )
        await self._conversations.flush(run.session_id, run.org_id, run.conversation)

    async def present_state(self, run: TurnRun) -> dict[str, str]:
        """The state of the session as the turn's note says it, by part."""
        files = await self.read_working_memory(run.session_id, run.exec_ctx.active_repository)
        return present_state(run.context_parts, run.exec_ctx, files, run.conversation)

    async def read_working_memory(self, session_id: str, active_repo: str = "") -> WorkingMemory:
        """The agent's own plan and progress files, the active repository's first."""
        driver = getattr(self._registry, "driver", None)
        if driver is None or not hasattr(driver, "read_file"):
            return None, None
        slug = active_repo.rstrip("/").split("/")[-1] if active_repo else ""
        folders = [f"{slug}/.majordome", ".majordome"] if slug else [".majordome"]

        async def first_of(name: str) -> str:
            for folder in folders:
                try:
                    text: str | None = await driver.read_file(session_id, f"{folder}/{name}")
                except Exception:
                    continue
                if text and text.strip():
                    return text[:MAX_WORKING_MEMORY_CHARS]
            return ""

        return await first_of("PLAN.md"), await first_of("PROGRESS.md")

    # --- figures ---------------------------------------------------------------------------

    def estimated_tokens(self, run: TurnRun) -> int:
        """The next request as the thresholds count it, before a provider has measured one."""
        tools = self._tools.for_request(run.whitelisted_tools)
        overhead = self._usage.overhead(run.react_model, run.seed_messages, tools)
        return overhead["overhead_tokens"] + request_tokens(run.react_model, run.conversation)

    async def emit_status(
        self,
        run: TurnRun,
        state: OrchestratorState,
        status: str,
        message: str,
        **extra: Any,
    ) -> None:
        payload: dict[str, Any] = {
            "state": state.value,
            "status": status,
            "message": message,
            **extra,
        }
        if run.react_model:
            generation = run.exec_ctx.policy.generation
            payload.update(self._context_manager.figures(run.react_model, generation))
            measured = run.exec_ctx.measured_prompt_tokens
            payload["context_tokens"] = measured or self.estimated_tokens(run)
        # The model call the turn is on, counted from 1, for the live progress line.
        payload.setdefault("step", run.step + 1)
        await run.emit("status", payload)
