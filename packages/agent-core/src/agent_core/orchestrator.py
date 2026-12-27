"""Async ReAct Orchestrator implementing AgentOrchestratorProtocol with modular subsystems."""

import asyncio
import dataclasses
import itertools
import json
import logging
import os
import time
import uuid
from collections import OrderedDict
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import asdict, dataclass, field, replace
from enum import Enum
from typing import Any, cast

from llm_gateway.pricing import estimate_cost_usd
from llm_gateway.reasoning import merge_reasoning_blocks
from llm_gateway.tokens import estimated_usage, request_tokens

from agent_core.argument_redaction import (
    Redact,
    redacted_for_checkpoint,
    redacted_for_storage,
)
from agent_core.checklist import (
    merge_verified_answers,
    stale_notice,
    verification_gate_notice,
)
from agent_core.context import (
    OBSERVED_WINDOW_RATIO,
    CompactionResult,
    ContextManager,
    ExecutionContext,
    Summarizer,
    current_execution_ctx,
    latest_person_request,
)
from agent_core.context_parts import (
    attachment_parts,
    present_state,
    prompt_parts,
    take_pending,
)
from agent_core.context_policy import with_cache_breakpoints
from agent_core.conversation_log import (
    ConversationUnavailableError,
    LogState,
    load_conversation,
    log_state,
)
from agent_core.decisions import gate_settled, unasked_decision_notice
from agent_core.dispatcher import ToolDispatcher
from agent_core.guidance import (
    in_effect_at_turn_start,
    render_index,
    servers_of_tools,
)
from agent_core.harness.engine import HarnessEngine
from agent_core.interaction import DecisionGateManager
from agent_core.leaked_calls import (
    LEAK_GIVE_UP,
    LEAK_NOTICE,
    MAX_LEAK_RETRIES,
    LeakFilter,
    contains_leaked_calls,
    strip_leaked_calls,
)
from agent_core.long_messages import as_read
from agent_core.model_scope import turn_model_scope
from agent_core.notes import automatic_turn_prompt, reminder, without_engine_notes
from agent_core.outcomes import exit_code, refused
from agent_core.pace import pace_notice
from agent_core.progress import (
    ABORT_OPTIONS,
    ABORT_TURN,
    LoopDetectionResult,
    ProgressTracker,
)
from agent_core.reasoning_guard import (
    StepReasoningOverrunError,
    decisive_request,
    detect_repetition_loop,
    reasoning_tokens_estimate,
)
from agent_core.retry_policy import execute_stream_with_retry
from agent_core.standing import skills_at_turn_start
from agent_core.step_status import describe_step
from agent_core.subagent_report import render_for_parent
from agent_core.subagent_roles import with_role_enum
from agent_core.subagent_scope import DELEGATION_TOOLS, gate_identity
from agent_core.subagents import SubagentRunner
from agent_core.summarizer import model_summarizer
from agent_core.tool_loading import (
    ALWAYS_LOADED,
    ESSENTIAL_TOOLS,
    catalogue,
    deferred_names,
    loading_for_window,
    with_companions,
)
from agent_core.tool_slot import human_wait
from agent_core.tools.patch_files import edited_paths
from agent_core.tools.registry import ToolRegistry
from agent_core.tools.switches import switched_off_tools
from agent_core.transcript import RecordingList, repair_tool_pairs
from agent_core.truncation import (
    CONTINUATION_NOTICE,
    CUT_REASONS,
    MAX_CONTINUATIONS,
    MAX_CUT_RETRIES,
    MAX_EMPTY_RETRIES,
    TRUNCATED,
    cut_answer_note,
    cut_calls_give_up,
    dangling_preface_notice,
    empty_reply_give_up,
    empty_reply_notice,
    is_dangling_tool_preface,
    join_parts,
    split_truncated,
    truncation_notice,
)
from agent_core.turn_context import (
    OWN_MEMORIES,
    SHARED_MEMORIES,
    added_note,
    after_compaction,
    context_note,
    end_attachments,
    image_note,
    keep_reasoning_valid,
    lasting,
    load_reasoning,
    withdraw_own_memories,
)
from agent_core.turn_end import (
    ANSWER_KEPT,
    COST_LIMIT_STATUS,
    close_unstarted,
    cost_limit_message,
    failed_message,
    is_finished_answer,
    stopped_message,
)
from agent_core.turn_stop import TurnStop, TurnStops
from specifications.interfaces.agent import (
    APPROVAL_GRANTED_PREFIX,
    DEFAULT_MAX_TURNS,
    NO_STEP_LIMIT,
    AgentEvent,
    AgentOrchestratorProtocol,
    ApprovalDetails,
    ApprovalRequest,
    ClusterRelayProtocol,
    FileDiff,
    GenerationParams,
    InteractiveQuestion,
    SteeringMessage,
    SubagentConfig,
    SubagentTaskRequest,
    SystemPrompt,
    TurnCallbacks,
    TurnMark,
    TurnPolicy,
)
from specifications.interfaces.compaction import CompactionCheckpoint, CompactionStoreProtocol
from specifications.interfaces.llm import (
    CONTEXT_WINDOW_EXCEEDED,
    AttachmentRef,
    ChatMessage,
    ContextWindowExceededError,
    LLMGatewayProtocol,
    ModelCatalogueProtocol,
    ModelExecutionError,
    ModelRequest,
    ModelRouterProtocol,
    StreamChunk,
    ToolDefinition,
    current_model_scope,
)
from specifications.interfaces.session import SessionFilesProtocol
from specifications.interfaces.transcript import TranscriptStoreProtocol

logger = logging.getLogger(__name__)

# Their ``role`` parameter lists the turn's roles, so the model cannot name one that does not exist.


class OrchestratorState(str, Enum):
    IDLE = "idle"
    RUNNING = "running"
    PLANNING = "planning"
    PAUSED_FOR_INPUT = "paused_for_input"
    WAITING = "waiting"
    COMPLETED = "completed"
    CANCELLED = "cancelled"
    ERROR = "error"


@dataclass
class _ModelReply:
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


LOADING_TOOLS = ALWAYS_LOADED - {"load_guidance"}


class _StreamCollector:
    """Folds one model stream into a reply, forwarding reasoning and answer text as they come."""

    def __init__(
        self,
        session_id: str,
        event_queue: asyncio.Queue[AgentEvent | None],
        emit_answer: Callable[[str, asyncio.Queue[AgentEvent | None], str], Awaitable[None]],
        reasoning_limit_tokens: int = 0,
    ) -> None:
        self.reasoning_limit_tokens = reasoning_limit_tokens
        self.session_id = session_id
        self.event_queue = event_queue
        self.emit_answer = emit_answer
        self.leak_filter = LeakFilter()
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
            await self.event_queue.put(
                AgentEvent(
                    event_type="thought",
                    session_id=self.session_id,
                    payload={"delta": chunk.reasoning_delta, "is_reasoning": True},
                )
            )
            await asyncio.sleep(0)
            self._check_reasoning_limit()
        if chunk.text_delta:
            self.text += chunk.text_delta
            await self.emit_answer(
                self.session_id, self.event_queue, self.leak_filter.feed(chunk.text_delta)
            )
            await asyncio.sleep(0)
        if chunk.tool_call_delta:
            self._add_tool_call_delta(chunk.tool_call_delta)

    def _check_reasoning_limit(self) -> None:
        acting = bool(self.text or self.tool_calls)
        if acting or not self.reasoning_limit_tokens:
            return
        if reasoning_tokens_estimate(self.reasoning) > self.reasoning_limit_tokens:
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

    def reply(self, cost_usd: float = 0.0) -> _ModelReply:
        return _ModelReply(
            self.text,
            self.tool_calls,
            self.reasoning,
            self.reasoning_blocks,
            self.finish_reason,
            cost_usd=cost_usd,
        )


@dataclass
class _TurnRun:
    """Everything one ReAct turn needs between its phases."""

    session_id: str
    org_id: str
    conversation: list[ChatMessage]
    seed_messages: list[ChatMessage]
    react_model: str
    turn_limit: int
    event_queue: asyncio.Queue[AgentEvent | None]
    whitelisted_tools: list[str] | None
    exec_ctx: ExecutionContext | None
    attachments: list[AttachmentRef]
    checklist_reminded: bool = False
    verification_reminded: bool = False
    decision_reminded: bool = False
    draft_answer: str | None = None
    cumulative_cost_usd: float = 0.0
    step_costs: list[float] = field(default_factory=list)
    leak_retries: int = 0
    empty_retries: int = 0
    cut_retries: int = 0
    continuations: int = 0
    # The parts of an answer the output limit cut, until the reply that ends it.
    answer_parts: list[str] = field(default_factory=list)
    step: int = 0
    last_compaction_step: int = -999
    # The window as a refusal showed it to be (0: none did): the rest of the turn keeps below it,
    # so that it does not compact for a refusal at every step.
    observed_window: int = 0
    # Engine instructions (see notes.py) to say with the next request, and those that hold for the
    # rest of the turn, which a compaction says again.
    next_notes: list[str] = field(default_factory=list)
    sticky_notes: list[str] = field(default_factory=list)
    progress_tracker: ProgressTracker = field(default_factory=ProgressTracker)
    # The state the turn started with, by part (see turn_context.py).
    context_parts: dict[str, str] = field(default_factory=dict)
    writing: asyncio.Lock = field(default_factory=asyncio.Lock)

    def stand(self, note: str) -> None:
        """Say ``note``, for the rest of the turn."""
        self.sticky_notes.append(note)
        self.next_notes.append(note)

    @property
    def is_stopped(self) -> bool:
        stop = self.exec_ctx.callbacks.stop if self.exec_ctx is not None else None
        return stop is not None and stop.stopped

    def on_last_step(self, step: int) -> bool:
        return self.turn_limit != NO_STEP_LIMIT and step >= self.turn_limit - 1


# How long a Stop waits for the database before it stops the turn all the same.
STOP_RECORD_SECONDS = 5.0


def _steering_payload(message: SteeringMessage) -> dict[str, Any]:
    return {
        "content": message.content,
        "message_id": message.message_id,
        "author_user_id": message.author_user_id,
    }


def _failure_kind(err: Exception) -> dict[str, Any]:
    """What the failed turn's host needs to name it: the platform's own refusal, or that the
    model provider is what failed, so it is not reported as an internal error."""
    if not isinstance(err, ModelExecutionError) or isinstance(err, ContextWindowExceededError):
        return {}
    return {"refusal": err.refusal} if err.refusal else {"error_kind": "provider"}


def _turn_number(exec_ctx: ExecutionContext | None) -> int | None:
    return exec_ctx.turn.index if exec_ctx is not None and exec_ctx.turn is not None else None


def _remember_reply(collector: _StreamCollector) -> _StreamCollector:
    """Keep the reply being streamed within reach of the turn: a Stop or a failure in the middle
    of it leaves what the person has read in the conversation."""
    ctx = current_execution_ctx.get()
    if ctx is not None:
        ctx.partial_reply = lambda: collector.text
    return collector


def _take_partial_reply(ctx: ExecutionContext | None) -> str:
    if ctx is None or ctx.partial_reply is None:
        return ""
    text, ctx.partial_reply = ctx.partial_reply(), None
    return text


class AsyncReActOrchestrator(AgentOrchestratorProtocol):
    """
    Autonomous ReAct execution engine managing reasoning, tool dispatch,
    and interactive human-in-the-loop decision gating.
    """

    PAUSED_FOR_INPUT = OrchestratorState.PAUSED_FOR_INPUT.value
    WAITING = OrchestratorState.WAITING.value
    RUNNING = OrchestratorState.RUNNING.value
    PLANNING = OrchestratorState.PLANNING.value
    IDLE = OrchestratorState.IDLE.value
    COMPLETED = OrchestratorState.COMPLETED.value
    CANCELLED = OrchestratorState.CANCELLED.value

    def __init__(
        self,
        gateway: LLMGatewayProtocol,
        registry: ToolRegistry,
        default_model: str = "",
        max_turns: int = DEFAULT_MAX_TURNS,
        subagent_configs: dict[str, SubagentConfig] | None = None,
        transcript_store: TranscriptStoreProtocol | None = None,
        compaction_store: CompactionStoreProtocol | None = None,
        catalogue: ModelCatalogueProtocol | None = None,
    ) -> None:
        self._gateway: LLMGatewayProtocol = gateway
        self._registry: ToolRegistry = registry
        self.default_model: str = default_model
        self.max_turns: int = max_turns
        self.fallback_models: list[str] = [
            m.strip()
            for m in (os.getenv("MAJORDOME_FALLBACK_MODELS") or "").split(",")
            if m.strip()
        ]

        # Decomposed modular subsystems
        self.dispatcher = ToolDispatcher(registry=registry)
        self.subagent_runner = SubagentRunner(
            gateway=gateway,
            registry=registry,
            configs=subagent_configs,
            dispatcher=self.dispatcher,
            catalogue=catalogue,
        )
        self._registry.bind_subagent_runner(self.subagent_runner)
        self.gates = DecisionGateManager()
        # Set by multi-replica deployments so decisions can reach the replica running the turn.
        self.cluster_relay: ClusterRelayProtocol | None = None
        # Wraps every wait on a human decision so the host can release scarce resources
        # (the process-wide turn slot) while the turn is parked.
        self.human_wait_scope: Callable[[], AbstractAsyncContextManager[None]] | None = None
        self.context_manager = ContextManager(catalogue=catalogue)
        # Messages the person sent while their session's turn runs, taken at its next step.
        self._live_turns: set[str] = set()
        self._steering: dict[str, list[SteeringMessage]] = {}
        self._overhead_cache: dict[tuple[str, int, tuple[str, ...]], dict[str, int]] = {}
        # Runs the turns of agents whose ``TurnPolicy.harness`` is set (the Claude Code or
        # Codex CLI); ``None``: such turns run the native loop.
        self.harness: HarnessEngine | None = None

        # The durable log is the source of truth; this is a bounded cache of live
        # conversations, rehydrated from the store when a session is not resident.
        self.transcript_store: TranscriptStoreProtocol | None = transcript_store
        self.compaction_store: CompactionStoreProtocol | None = compaction_store
        self.max_cached_sessions: int = int(
            os.getenv("MAJORDOME_MAX_CACHED_SESSIONS", "256") or 256
        )
        self._session_histories: OrderedDict[str, list[ChatMessage]] = OrderedDict()
        self._session_states: dict[str, str] = {}
        # What the log held when this process last wrote it (see ``conversation_log``).
        self._log_states: dict[str, LogState] = {}
        # The stop switch of every turn accepted here, running or not, and the host's durable
        # record of a Stop, written before anything is cancelled.
        self.stops = TurnStops()
        self.record_stop: Callable[[str], Awaitable[None]] | None = None
        # Messages handed to the live turn, so none is given to it twice.
        self._steered: dict[str, set[str]] = {}
        self._active_tasks: dict[str, asyncio.Task[None]] = {}

    @asynccontextmanager
    async def parked(self) -> AsyncIterator[None]:
        """Wrap a wait for someone outside (a person, a run's caller), which may take hours: the
        waiting tool call keeps no concurrency permit and its clock stops (human_wait), and the
        host may release the process-wide turn slot."""
        async with human_wait():
            if self.human_wait_scope is None:
                yield
                return
            async with self.human_wait_scope():
                yield

    async def _wait_for_human(self, wait_event: asyncio.Event) -> None:
        async with self.parked():
            await wait_event.wait()

    async def _conversation_for(self, session_id: str, org_id: str) -> list[ChatMessage]:
        """The live conversation of a session, read from the durable log unless this process's
        copy is what the log still holds."""
        resident = self._session_histories.get(session_id)
        store, compactions = self.transcript_store, self.compaction_store
        loaded: list[ChatMessage] = []
        if resident is not None:
            self._session_histories.move_to_end(session_id)
            if store is None:
                return resident
            state = await log_state(store, compactions, session_id, org_id)
            if state == self._log_states.get(session_id):
                return resident
            # Another replica ran a turn, or the log was rewritten: this copy is out of date.
            await self._flush_transcript(session_id, org_id, resident)
        if store is not None:
            loaded = await load_conversation(store, compactions, session_id, org_id)
        # Older versions stored control notices as mid-history system messages; they must not
        # reach a provider again (see notes.py).
        repaired = repair_tool_pairs(without_engine_notes(loaded))
        load_reasoning(repaired)
        conversation = RecordingList(repaired)
        if store is not None:
            # Written with the turn's own messages, once it is sure to be this process's: the call
            # may be another replica's, whose result is still to come.
            existing_ids = {m.tool_call_id for m in loaded if m.role == "tool"}
            conversation.restore_pending(
                [m for m in repaired if m.role == "tool" and m.tool_call_id not in existing_ids]
            )
            self._log_states[session_id] = await log_state(store, compactions, session_id, org_id)
        self._session_histories[session_id] = conversation
        return conversation

    async def _settle_conversation(
        self, session_id: str, org_id: str, conversation: list[ChatMessage]
    ) -> None:
        """Write what is left of a turn's conversation, and note the log as this process left it."""
        if not await self._flush_transcript(session_id, org_id, conversation):
            self._session_histories.pop(session_id, None)
            self._log_states.pop(session_id, None)
            return
        if self.transcript_store is None:
            return
        try:
            self._log_states[session_id] = await log_state(
                self.transcript_store, self.compaction_store, session_id, org_id
            )
        except ConversationUnavailableError:
            self._log_states.pop(session_id, None)  # the next turn reads the log again

    async def compact_history(
        self,
        session_id: str,
        org_id: str,
        model: str | None = None,
        generation: GenerationParams | None = None,
    ) -> CompactionResult | None:
        """Compact a session's history on request, for the window ``generation`` gives the model;
        ``None`` when there is nothing to summarise yet. Only between its turns (the caller holds
        the session's lock): a running turn's log has calls without their results yet."""
        conversation = await self._conversation_for(session_id, org_id)
        await self._flush_transcript(session_id, org_id, conversation)
        if isinstance(conversation, RecordingList) and conversation.pending:
            raise ConversationUnavailableError
        if self.transcript_store is not None:
            # From the log, where secrets are redacted: the checkpoint is stored too.
            self._session_histories.pop(session_id, None)
            conversation = await self._conversation_for(session_id, org_id)
        if len(conversation) < 3:
            return None
        effective_model = model or self.default_model
        generation = generation or GenerationParams()
        # A manual compaction has no turn, so no tool set to share a cache with.
        summarize = self._make_summarizer(effective_model)
        cleaned = await self.context_manager.enforce_hygiene_async(
            effective_model,
            list(conversation),
            summarize=summarize,
            force_compaction=True,
            overrides=generation.context_windows,
            target_tokens=generation.context_target_tokens,
            reserve_tokens=generation.max_tokens or 0,
        )
        if not cleaned.compacted:
            # Too few steps to summarise any, however large: what hygiene cut of them is for one
            # request, and a checkpoint would have nothing to keep.
            return None
        del conversation[:]
        conversation.extend(cleaned)
        await self._record_checkpoint(session_id, org_id, cleaned, conversation)
        # The next turn says again what the compaction removed of the notes.
        conversation.append(after_compaction({}, conversation))
        await self._flush_transcript(session_id, org_id, conversation)
        return cleaned

    async def _flush_transcript(
        self, session_id: str, org_id: str, conversation: list[ChatMessage]
    ) -> bool:
        """Persist messages appended since the last flush; failures are retried next time.
        ``False`` when the turn is no longer this process's, which then writes nothing."""
        if self.transcript_store is None or not isinstance(conversation, RecordingList):
            return True
        pending = conversation.take_pending()
        if not pending:
            return True
        ctx = current_execution_ctx.get()
        redact, redact_prose = self._redactions()
        try:
            if ctx is not None and ctx.session_id == session_id and ctx.callbacks.holds is not None:
                if not await ctx.callbacks.holds():
                    return False
            await self.transcript_store.append(
                session_id,
                org_id,
                [redacted_for_storage(message, redact, redact_prose) for message in pending],
            )
        except Exception:
            logger.exception("Transcript flush failed for session %s", session_id)
            conversation.restore_pending(pending)
        except asyncio.CancelledError:
            # A Stop in the middle: the turn's last write takes them up again.
            conversation.restore_pending(pending)
            raise
        return True

    def _evict_idle_sessions(self) -> None:
        """Drop least-recently-used conversations beyond the cache bound.

        Only with a durable store (otherwise eviction would lose the conversation) and
        never a session with a running turn or unflushed messages.
        """
        if self.transcript_store is None:
            return
        for session_id in list(self._session_histories):
            if len(self._session_histories) <= self.max_cached_sessions:
                break
            conversation = self._session_histories[session_id]
            busy = session_id in self._active_tasks or (
                isinstance(conversation, RecordingList) and conversation.pending
            )
            if busy:
                continue
            del self._session_histories[session_id]
            self._session_states.pop(session_id, None)
            self._log_states.pop(session_id, None)

    @property
    def gateway(self) -> LLMGatewayProtocol:
        """Expose LLM gateway instance for follow-up suggestions and direct model queries."""
        return self._gateway

    @property
    def registry(self) -> ToolRegistry:
        """Expose ToolRegistry instance for dynamic tools and external MCP binding."""
        return self._registry

    # Backward-compatibility properties for tests inspecting internal state
    @property
    def _file_locks(self) -> dict[tuple[str, str], list[Any]]:
        return self.dispatcher._file_locks

    @property
    def _pending_questions(self) -> dict[str, Any]:
        return self.gates._pending_questions

    @property
    def _question_answers(self) -> dict[str, Any]:
        return self.gates._question_answers

    @property
    def _pending_approvals(self) -> dict[str, Any]:
        return self.gates._pending_approvals

    @property
    def _approval_decisions(self) -> dict[str, Any]:
        return self.gates._approval_decisions

    def get_session_state(self, session_id: str) -> str:
        """Return the current execution state of an agent session."""
        return self._session_states.get(session_id, OrchestratorState.IDLE.value)

    def _build_turn_callbacks(
        self,
        session_id: str,
        event_queue: asyncio.Queue[AgentEvent | None],
        parent_model: str | None = None,
        model_router: ModelRouterProtocol | None = None,
        external: TurnCallbacks | None = None,
    ) -> TurnCallbacks:
        """Collaborators for one turn, closed over this turn's queue and session.

        They travel on the turn's ``ExecutionContext`` rather than being installed on the
        shared registry, so concurrent turns cannot answer each other's approvals.
        ``external`` carries the transport's own collaborators (sandbox provisioning,
        rename, knowledge search, skills).
        """

        def _on_diff(diff: FileDiff) -> None:
            event = AgentEvent(
                event_type="file_diff",
                session_id=session_id,
                payload=asdict(diff),
            )
            event_queue.put_nowait(event)

        async def _on_question(
            question: str,
            options: list[str],
            is_multi_select: bool,
            default_rec: str | None,
        ) -> str:
            question_id = f"q_{uuid.uuid4().hex[:8]}"
            q_obj = InteractiveQuestion(
                question_id=question_id,
                question_text=question,
                options=options,
                is_multi_select=is_multi_select,
                default_recommended_option=default_rec,
            )
            wait_event = asyncio.Event()
            self.gates.register_question(question_id, session_id, wait_event, q_obj)
            self._session_states[session_id] = OrchestratorState.PAUSED_FOR_INPUT.value

            await event_queue.put(
                AgentEvent(
                    event_type="interactive_question",
                    session_id=session_id,
                    payload={**asdict(q_obj), **_asker()},
                )
            )
            await event_queue.put(
                AgentEvent(
                    event_type="status",
                    session_id=session_id,
                    payload={
                        "state": OrchestratorState.PAUSED_FOR_INPUT.value,
                        "question_id": question_id,
                    },
                )
            )

            answered = False
            try:
                await self._wait_for_human(wait_event)
                answered = True
            finally:
                answer = self.gates.forget_question(question_id)
                self._close_to_others(question_id, current_execution_ctx.get())
                event_queue.put_nowait(gate_settled(session_id, question_id, answered))

            if external is not None and external.stop is not None and external.stop.stopped:
                return "Execution was cancelled by the user."

            selected_options, custom_text = answer
            self._session_states[session_id] = OrchestratorState.RUNNING.value
            await event_queue.put(
                AgentEvent(
                    event_type="status",
                    session_id=session_id,
                    payload={"state": OrchestratorState.RUNNING.value},
                )
            )
            return f"User response: {', '.join(selected_options)}. Notes: {custom_text or 'None'}"

        def _on_plan(tasks: list[dict[str, Any]]) -> None:
            event = AgentEvent(
                event_type="plan_updated",
                session_id=session_id,
                payload={"session_id": session_id, "tasks": tasks},
            )
            event_queue.put_nowait(event)

        async def _on_subagent(role: str, task: str, context: str = "") -> str:
            sub_req = SubagentTaskRequest(role=role, task=task, context=context)
            sub_res = await self.subagent_runner.run(
                request=sub_req,
                session_id=session_id,
                event_queue=event_queue,
                default_model=parent_model or self.default_model,
            )
            return render_for_parent(sub_res)

        def _asker() -> dict[str, str]:
            """Which child raised a gate, when a subagent did (the card names it)."""
            ctx = current_execution_ctx.get()
            return gate_identity(ctx.subagent if ctx is not None else None)

        async def _on_approval(
            action_type: str,
            description: str,
            risk_level: str,
            details: ApprovalDetails | None = None,
        ) -> str:
            """Pause the turn until a human approves or denies a sensitive action."""
            action_id = f"ap_{uuid.uuid4().hex[:8]}"
            approval = ApprovalRequest(
                action_id=action_id,
                action_type=action_type,
                command_or_path=description,
                risk_level=risk_level,
                tool=details.tool if details else "",
                arguments=dict(details.arguments) if details else {},
                diff=details.diff if details else "",
                repository=details.repository if details else "",
            )
            wait_event = asyncio.Event()
            self.gates.register_approval(action_id, session_id, wait_event, approval)
            self._session_states[session_id] = OrchestratorState.PAUSED_FOR_INPUT.value

            await event_queue.put(
                AgentEvent(
                    event_type="approval_required",
                    session_id=session_id,
                    payload={**asdict(approval), **_asker()},
                )
            )
            await event_queue.put(
                AgentEvent(
                    event_type="status",
                    session_id=session_id,
                    payload={
                        "state": OrchestratorState.PAUSED_FOR_INPUT.value,
                        "action_id": action_id,
                    },
                )
            )

            answered = False
            try:
                await self._wait_for_human(wait_event)
                answered = True
            finally:
                approved = self.gates.forget_approval(action_id)
                event_queue.put_nowait(gate_settled(session_id, action_id, answered))

            if external is not None and external.stop is not None and external.stop.stopped:
                return "Approval aborted: execution was cancelled by the user."

            self._session_states[session_id] = OrchestratorState.RUNNING.value
            await event_queue.put(
                AgentEvent(
                    event_type="status",
                    session_id=session_id,
                    payload={"state": OrchestratorState.RUNNING.value},
                )
            )
            if approved:
                return f"{APPROVAL_GRANTED_PREFIX}: proceed with '{action_type}'."
            return (
                f"Denied by the user: do NOT perform '{action_type}'. "
                "Acknowledge the decision and continue with a safe alternative."
            )

        return replace(
            external or TurnCallbacks(),
            diff=_on_diff,
            question=_on_question,
            plan=_on_plan,
            subagent=_on_subagent,
            approval=_on_approval,
        )

    def process_user_turn(
        self,
        session_id: str,
        user_message: str,
        model: str | None = None,
        system_prompt: str | None = None,
        system_prompt_parts: SystemPrompt | None = None,
        whitelisted_tools: list[str] | None = None,
        denied_tools: frozenset[str] | None = None,
        tenant_org_id: str = "default_org",
        tenant_user_id: str = "dev_user",
        max_turns: int | None = None,
        attachments: list[AttachmentRef] | None = None,
        model_router: ModelRouterProtocol | None = None,
        zero_retention: bool = False,
        region: str = "",
        enabled_toolsets: frozenset[str] | None = None,
        callbacks: TurnCallbacks | None = None,
        policy: TurnPolicy | None = None,
        synthetic_prompt: bool = False,
    ) -> AsyncIterator[AgentEvent]:
        event_queue: asyncio.Queue[AgentEvent | None] = asyncio.Queue()
        effective_model = model or self.default_model
        callbacks = callbacks or TurnCallbacks()
        if callbacks.stop is None:
            callbacks = replace(callbacks, stop=TurnStop())
            self.stops.register(session_id, cast(TurnStop, callbacks.stop))

        # Wire contextvars execution context for multi-session concurrency safety
        exec_ctx = ExecutionContext(
            session_id=session_id,
            event_queue=event_queue,
            parent_model=effective_model,
            tenant_org_id=tenant_org_id,
            tenant_user_id=tenant_user_id,
            others_spoke=policy is not None and policy.others_spoke,
            root_session_id=session_id,
            allowed_tools=(
                frozenset(whitelisted_tools)
                if whitelisted_tools is not None and "*" not in whitelisted_tools
                else None
            ),
            denied_tools=self._denied_for(denied_tools, policy),
            zero_retention=zero_retention,
            region=region,
            enabled_toolsets=enabled_toolsets or frozenset(),
            plan_mode=(policy or TurnPolicy()).permission_mode == "plan",
            policy=policy or TurnPolicy(),
            sandbox_capabilities=(policy.sandbox_capabilities if policy is not None else None),
            active_repository=(policy.active_repository if policy is not None else ""),
            agent_env=dict(policy.agent_env) if policy is not None else {},
            turn=policy.turn if policy is not None else None,
            callbacks=self._build_turn_callbacks(
                session_id,
                event_queue,
                parent_model=effective_model,
                model_router=model_router,
                external=callbacks,
            ),
        )
        current_execution_ctx.set(exec_ctx)
        # Every model call this turn makes (ReAct steps, subagents, and the title/summary/
        # follow-up calls the caller makes afterwards) is attributed to, and budget-checked
        # for, this tenant, member and session.
        current_model_scope.set(
            turn_model_scope(
                tenant_org_id,
                tenant_user_id,
                session_id,
                exec_ctx.policy,
                zero_retention=zero_retention,
                region=region,
                call_role="react",
            )
        )

        self._session_states[session_id] = OrchestratorState.RUNNING.value
        harness_spec = exec_ctx.policy.harness
        if harness_spec is not None and self.harness is not None:
            harness_task = asyncio.create_task(
                self._run_harness_turn(
                    session_id,
                    user_message,
                    event_queue,
                    exec_ctx,
                    synthetic_prompt,
                    attachments or [],
                )
            )
            return self._drain(session_id, event_queue, harness_task, exec_ctx)
        react_model = model_router.model_for("react") if model_router else effective_model
        system_prompt, system_prompt_parts = self._defer_tools(
            exec_ctx, whitelisted_tools, system_prompt, system_prompt_parts, react_model
        )

        task = asyncio.create_task(
            self._run_react_cycle(
                session_id,
                user_message,
                event_queue,
                model=effective_model,
                system_prompt=system_prompt,
                system_prompt_parts=system_prompt_parts,
                whitelisted_tools=whitelisted_tools,
                exec_ctx=exec_ctx,
                max_turns=max_turns,
                attachments=attachments,
                model_router=model_router,
                synthetic_prompt=synthetic_prompt,
            )
        )
        return self._drain(session_id, event_queue, task, exec_ctx)

    def _drain(
        self,
        session_id: str,
        event_queue: asyncio.Queue[AgentEvent | None],
        task: asyncio.Task[None],
        exec_ctx: ExecutionContext,
    ) -> AsyncIterator[AgentEvent]:
        """The turn's events until its task ends, however it ends.

        The end marker comes from the task itself, not from code inside it: a task cancelled
        before its first step runs none of its own, and its reader would wait for ever."""
        task.add_done_callback(lambda _done: event_queue.put_nowait(None))
        self._active_tasks[session_id] = task
        if exec_ctx.callbacks.stop is not None:
            exec_ctx.callbacks.stop.cancels(task)
        return self._events_of(session_id, event_queue, task)

    async def _events_of(
        self,
        session_id: str,
        event_queue: asyncio.Queue[AgentEvent | None],
        task: asyncio.Task[None],
    ) -> AsyncIterator[AgentEvent]:
        try:
            while (event := await event_queue.get()) is not None:
                yield event
            if not task.cancelled() and (err := task.exception()) is not None:
                raise err
        finally:
            if not task.done():
                # Its reader failed or left: an agent nobody follows must not go on acting.
                task.cancel()
                await asyncio.wait({task})
            if self._active_tasks.get(session_id) is task:
                del self._active_tasks[session_id]

    async def _run_harness_turn(
        self,
        session_id: str,
        user_message: str,
        event_queue: asyncio.Queue[AgentEvent | None],
        exec_ctx: ExecutionContext,
        synthetic_prompt: bool,
        attachments: list[AttachmentRef],
    ) -> None:
        """Run the turn through the agent's external harness instead of the ReAct loop."""
        # The CLI has no context note the platform rebuilds each step: guidance and a cloned
        # repository's instructions reach it in the tool's result.
        exec_ctx.guidance_in_result = True
        current_execution_ctx.set(exec_ctx)
        org_id = exec_ctx.tenant_org_id
        spec = exec_ctx.policy.harness
        assert self.harness is not None and spec is not None
        stop = exec_ctx.callbacks.stop
        conversation = await self._conversation_for(session_id, org_id)
        # Before the run: each message sent meanwhile moves the context on to the next number.
        model = self.default_model
        conversation.append(await self._request(user_message, model, synthetic_prompt, exec_ctx))
        try:
            if not await self._opened(session_id, org_id, conversation, exec_ctx):
                return
            end = await self.harness.run_turn(
                spec=spec,
                prompt=user_message,
                exec_ctx=exec_ctx,
                synthetic=synthetic_prompt,
                attachments=attachments,
            )
            # The exchange joins the model transcript, so a native turn later in the session
            # (the agent switched back) reads it like any earlier turn.
            if end.answer:
                conversation.append(ChatMessage(role="assistant", content=end.answer))
            self._session_states[session_id] = (
                OrchestratorState.ERROR.value
                if end.error
                else OrchestratorState.WAITING.value
                if end.waiting
                else OrchestratorState.COMPLETED.value
            )
        except asyncio.CancelledError:
            if stop is not None and stop.stopped:
                conversation.append(stopped_message(""))
            raise
        finally:
            await self._settle_conversation(session_id, org_id, conversation)
            self._evict_idle_sessions()

    async def _as_read(
        self,
        text: str,
        session_id: str,
        model: str,
        exec_ctx: ExecutionContext | None,
        session_files: SessionFilesProtocol | None = None,
    ) -> str:
        """What the person wrote, as the conversation keeps it (see long_messages.py)."""
        generation = exec_ctx.policy.generation if exec_ctx is not None else GenerationParams()
        if exec_ctx is not None:
            session_files = exec_ctx.callbacks.session_files
        return await as_read(
            text,
            session_id,
            self.context_manager.figures(model, generation)["context_limit"],
            getattr(self._registry, "driver", None),
            session_files,
        )

    async def _request(
        self,
        text: str,
        model: str,
        automatic: bool,
        exec_ctx: ExecutionContext | None,
        attachments: list[AttachmentRef] | None = None,
        session_id: str = "",
    ) -> ChatMessage:
        """The message a turn adds to the model's log before anything else. The person's files
        stay on it for the whole turn: a mockup is still there when the last step is written."""
        session_id = exec_ctx.session_id if exec_ctx is not None else session_id
        content = await self._as_read(text, session_id, model, exec_ctx)
        message = (
            automatic_turn_prompt(content)
            if automatic
            else ChatMessage(role="user", content=content)
        )
        return replace(message, turn=_turn_number(exec_ctx), attachments=attachments or None)

    async def _opened(
        self,
        session_id: str,
        org_id: str,
        conversation: list[ChatMessage],
        exec_ctx: ExecutionContext | None,
    ) -> bool:
        """Write the turn's opening message, then have the host record that the turn started;
        ``False`` when it must not run (it was stopped meanwhile)."""
        await self._flush_transcript(session_id, org_id, conversation)
        opened = exec_ctx.callbacks.opened if exec_ctx is not None else None
        if opened is None or await opened():
            return True
        self._session_states[session_id] = OrchestratorState.CANCELLED.value
        conversation.append(stopped_message(""))
        return False

    async def record_unstarted_turn(
        self,
        session_id: str,
        org_id: str,
        user_message: str,
        turn: TurnMark | None,
        session_files: SessionFilesProtocol | None = None,
    ) -> None:
        """Keep a message whose turn was stopped before it began: the next turn must know that it
        was sent, and that nothing was done about it."""
        conversation = await self._conversation_for(session_id, org_id)
        content = await self._as_read(
            user_message, session_id, self.default_model, None, session_files
        )
        request = ChatMessage(role="user", content=content, turn=turn.index if turn else None)
        close_unstarted(conversation, request)
        await self._settle_conversation(session_id, org_id, conversation)

    @staticmethod
    async def _emit_answer_text(
        session_id: str, event_queue: asyncio.Queue[AgentEvent | None], text: str
    ) -> None:
        """Stream a piece of the answer to the client (nothing for an empty or withheld piece)."""
        if text:
            await event_queue.put(
                AgentEvent(
                    event_type="thought",
                    session_id=session_id,
                    payload={"delta": text, "is_reasoning": False},
                )
            )

    async def _stream_model_step(
        self,
        session_id: str,
        messages: list[ChatMessage],
        event_queue: asyncio.Queue[AgentEvent | None],
        model: str | None = None,
        whitelisted_tools: list[str] | None = None,
        role: str = "react",
        tool_choice: str | None = None,
    ) -> _ModelReply:
        tools_for_request = self._tools_for_request(whitelisted_tools)

        exec_ctx = current_execution_ctx.get()
        generation = exec_ctx.policy.generation if exec_ctx else GenerationParams()
        # The same on every step: a provider reads its cache of the messages only then.
        effective_budget = generation.thinking_budget_tokens
        request = ModelRequest(
            model=model or self.default_model,
            messages=messages,
            tools=tools_for_request,
            # Organization fail-over models first, then the deployment-wide ones.
            fallback_models=[*generation.fallback_models, *self.fallback_models],
            tool_choice=tool_choice,
            thinking_budget_tokens=effective_budget,
            reasoning_effort=generation.reasoning_effort,
            # None leaves the provider's own (GenerationParams: a reasoning model by default).
            temperature=generation.temperature,
            max_tokens=generation.max_tokens,
            # Model data governance: every request this turn makes carries
            # the org's zero-retention/region requirement.
            zero_retention=exec_ctx.zero_retention if exec_ctx else False,
            region=exec_ctx.region if exec_ctx else "",
        )

        asked_with: ChatMessage | None = None
        limit = generation.reasoning_step_limit_tokens if role == "react" else 0
        if limit > 0 and effective_budget and limit <= effective_budget:
            limit = effective_budget + 2048
        try:
            stream, eff_model = await self._execute_stream(request, session_id, event_queue, limit)
        except StepReasoningOverrunError as overrun:
            aborted = overrun.collector
            assert isinstance(aborted, _StreamCollector)
            await self._report_step_usage(
                aborted,
                request.model,
                messages,
                tools_for_request,
                role,
                exec_ctx,
                session_id,
                event_queue,
                finish_reason="reasoning_limit",
            )
            await self._announce_decision_retry(session_id, event_queue, limit)
            decisive = decisive_request(
                request,
                openrouter=request.model.startswith("openrouter/"),
                partial_reasoning=aborted.reasoning,
            )
            asked_with = decisive.messages[-1]
            stream, eff_model = await self._execute_stream(decisive, session_id, event_queue, 0)
        await self._emit_answer_text(session_id, event_queue, stream.leak_filter.finish())
        step_cost = await self._report_step_usage(
            stream, eff_model, messages, tools_for_request, role, exec_ctx, session_id, event_queue
        )
        if exec_ctx is not None:
            exec_ctx.partial_reply = None
        return replace(stream.reply(cost_usd=step_cost), asked_with=asked_with)

    async def _execute_stream(
        self,
        request: ModelRequest,
        session_id: str,
        event_queue: asyncio.Queue[AgentEvent | None],
        reasoning_limit_tokens: int,
    ) -> tuple[_StreamCollector, str]:
        ctx = current_execution_ctx.get()
        return await execute_stream_with_retry(
            gateway=self._gateway,
            request=request,
            collector_factory=lambda: _remember_reply(
                _StreamCollector(
                    session_id, event_queue, self._emit_answer_text, reasoning_limit_tokens
                )
            ),
            feed_chunk=lambda collector, chunk: collector.feed(chunk),
            session_id=session_id,
            event_queue=event_queue,
            health=ctx.provider_health if ctx else None,
        )

    @staticmethod
    async def _announce_decision_retry(
        session_id: str, event_queue: asyncio.Queue[AgentEvent | None], limit: int
    ) -> None:
        await event_queue.put(
            AgentEvent(
                event_type="thought",
                session_id=session_id,
                payload={
                    "delta": (
                        f"\n[Reasoned past {limit:,} tokens without acting: asking again with "
                        "reasoning off so the step decides.]\n"
                    ),
                    "is_reasoning": True,
                },
            )
        )

    async def _report_step_usage(
        self,
        stream: _StreamCollector,
        eff_model: str,
        messages: list[ChatMessage],
        tools_for_request: list[ToolDefinition],
        role: str,
        exec_ctx: ExecutionContext | None,
        session_id: str,
        event_queue: asyncio.Queue[AgentEvent | None],
        finish_reason: str | None = None,
    ) -> float:
        """Record one call's usage in the ledger and publish its ``model_usage`` event."""
        reported_usage = stream.reported_usage

        # Record usage telemetry into gateway ledger for org and user accounting
        cur_ctx = current_execution_ctx.get()
        t_org = cur_ctx.tenant_org_id if cur_ctx else "default_org"
        t_user = cur_ctx.tenant_user_id if cur_ctx else "dev_user"

        if reported_usage:
            p_toks = reported_usage.get("prompt_tokens", 0)
            if exec_ctx is not None and role == "react":
                exec_ctx.measured_prompt_tokens = p_toks
            c_toks = reported_usage.get("completion_tokens", 0)
            cache_read = reported_usage.get("cache_read_tokens", 0)
            cache_creation = reported_usage.get("cache_creation_tokens", 0)
        else:
            p_toks, c_toks = estimated_usage(
                eff_model, messages, tools_for_request, stream.produced_text()
            )
            cache_read = 0
            cache_creation = 0

        try:
            if hasattr(self._gateway, "record_usage") and not getattr(
                self._gateway, "records_usage", False
            ):
                await self._gateway.record_usage(
                    tenant_org_id=t_org,
                    tenant_user_id=t_user,
                    model=eff_model,
                    prompt_tokens=p_toks,
                    completion_tokens=c_toks,
                    cache_read_tokens=cache_read,
                    cache_creation_tokens=cache_creation,
                )
        except Exception:
            # Telemetry logging failure should not fail agent execution
            pass

        # Internal per-turn telemetry for cost attribution: the turn handler
        # folds these into the trace's `tokens` object. It is never published to the event
        # bus, so it adds no WebSocket frame.
        step_cost = (
            stream.reported_cost
            if stream.reported_cost is not None
            else estimate_cost_usd(eff_model, p_toks, c_toks, cache_read, cache_creation)
        )
        await event_queue.put(
            AgentEvent(
                event_type="model_usage",
                session_id=session_id,
                payload={
                    "model": eff_model,
                    "role": role,
                    "prompt_tokens": p_toks,
                    "completion_tokens": c_toks,
                    "cache_read_tokens": cache_read,
                    "cache_creation_tokens": cache_creation,
                    "cost_usd": step_cost,
                    "finish_reason": finish_reason or stream.finish_reason or "stop",
                    "duration_ms": int((time.monotonic() - stream.started_at) * 1000),
                    "reasoning_chars": len(stream.reasoning),
                    "reasoning_refused": stream.reasoning_refused,
                    **self._overhead_figures(eff_model, messages, tools_for_request),
                    **self._window_figures(eff_model, exec_ctx),
                },
            )
        )
        return step_cost

    def _overhead_figures(
        self, model: str, messages: list[ChatMessage], tools: list[ToolDefinition]
    ) -> dict[str, int]:
        """What every request of the turn pays before the conversation, and what it is made of.

        ``overhead_tokens`` is the system prompt plus the tool definitions; the parts say which
        of the two to shrink. Counted once per distinct prompt and tool set, since tokenizing 80
        schemas on every step would cost more than the figure is worth.
        """
        system = [m for m in messages if m.role == "system"]
        key = (model, sum(len(m.content or "") for m in system), tuple(t.name for t in tools))
        cached = self._overhead_cache.get(key)
        if cached is None:
            cached = {
                "overhead_system_tokens": request_tokens(model, system, []),
                "overhead_tool_tokens": request_tokens(model, [], tools),
                "overhead_tools_sent": len(tools),
            }
            cached["overhead_tokens"] = request_tokens(model, system, tools)
            if len(self._overhead_cache) > 64:
                self._overhead_cache.clear()
            self._overhead_cache[key] = cached
        return cached

    def _window_figures(self, model: str, exec_ctx: ExecutionContext | None) -> dict[str, Any]:
        """The window the context hygiene works against for this model, and where it came from."""
        overrides = exec_ctx.policy.generation.context_windows if exec_ctx else ()
        limit = self.context_manager.resolve_context_limit(model, overrides)
        return {"context_window": limit.tokens, "context_window_source": limit.source}

    async def _execute_tool_calls(
        self,
        session_id: str,
        tool_calls_raw: dict[int, dict[str, Any]],
        event_queue: asyncio.Queue[AgentEvent | None],
        messages: list[ChatMessage],
    ) -> None:
        await self.dispatcher.execute_tool_calls(session_id, tool_calls_raw, event_queue, messages)

    @staticmethod
    def _build_seed_messages(
        parts: SystemPrompt | None, fallback_text: str | None
    ) -> list[ChatMessage]:
        """The one leading system message of every request: the session-stable prompt.

        What changes from turn to turn is a note of the conversation instead (turn_context.py): a
        request is cached up to the first byte that differs, so placed before the history it
        would make the whole history uncacheable.
        """
        prompt = parts or SystemPrompt.from_text(fallback_text)
        if not prompt.stable:
            return []
        return [ChatMessage(role="system", content=prompt.stable, cacheable=True)]

    def _make_summarizer(self, model: str, tools: list[ToolDefinition] | None = None) -> Summarizer:
        return model_summarizer(self._gateway, model, tools)

    async def _read_working_memory(
        self, session_id: str, active_repo: str = ""
    ) -> tuple[str | None, str | None]:
        driver = getattr(self._registry, "driver", None)
        if driver is None or not hasattr(driver, "read_file"):
            return None, None
        plan_md, progress_md = None, None
        repo_slug = active_repo.rstrip("/").split("/")[-1] if active_repo else ""
        plan_paths = (
            [f"{repo_slug}/.majordome/PLAN.md", ".majordome/PLAN.md"]
            if repo_slug
            else [".majordome/PLAN.md"]
        )
        prog_paths = (
            [f"{repo_slug}/.majordome/PROGRESS.md", ".majordome/PROGRESS.md"]
            if repo_slug
            else [".majordome/PROGRESS.md"]
        )
        for p in plan_paths:
            try:
                plan_md = await driver.read_file(session_id, p)
                if plan_md and plan_md.strip():
                    plan_md = plan_md[:50000]
                    break
            except Exception:
                pass
        for p in prog_paths:
            try:
                progress_md = await driver.read_file(session_id, p)
                if progress_md and progress_md.strip():
                    progress_md = progress_md[:50000]
                    break
            except Exception:
                pass
        return plan_md, progress_md

    async def _prepare_dispatch_messages_async(
        self,
        model: str,
        seed_messages: list[ChatMessage],
        conversation: list[ChatMessage],
        whitelisted_tools: list[str] | None = None,
        force_compaction: bool = False,
        run: _TurnRun | None = None,
    ) -> list[ChatMessage]:
        """Compose the request payload with model-summarized compaction when needed."""
        exec_ctx = current_execution_ctx.get()
        if run is not None and exec_ctx is not None and exec_ctx.others_spoke:
            run.context_parts.pop(OWN_MEMORIES, None)
            withdraw_own_memories(conversation)
        messages = [*seed_messages, *conversation]
        tools = self._tools_for_request(whitelisted_tools)
        generation = exec_ctx.policy.generation if exec_ctx else GenerationParams()
        targets = [generation.context_target_tokens, run.observed_window if run else 0]
        if run and isinstance(conversation, RecordingList) and conversation.pending:
            await self._flush_transcript(run.session_id, run.org_id, conversation)

        cleaned = await self.context_manager.enforce_hygiene_async(
            model,
            messages,
            # The turn's own model: any other would read the whole conversation uncached.
            summarize=self._make_summarizer(model, tools),
            tools=tools,
            measured_tokens=exec_ctx.measured_prompt_tokens if exec_ctx else 0,
            overrides=generation.context_windows,
            step=run.step if run else None,
            last_compaction_step=run.last_compaction_step if run else None,
            force_compaction=force_compaction,
            target_tokens=min((t for t in targets if t > 0), default=0),
            reserve_tokens=generation.max_tokens or 0,
        )
        if cleaned != messages:
            if exec_ctx is not None:
                exec_ctx.measured_prompt_tokens = 0  # measured before compaction
            del conversation[:]
            conversation.extend(cleaned[len(seed_messages) :])

            if cleaned.compacted and run is not None:
                run.last_compaction_step = run.step
                await self._record_and_emit_compaction(run, cleaned)
                await self._say_again(run)
        keep_reasoning_valid(conversation, model, seed_messages, tools)
        return [*seed_messages, *conversation]

    async def _say_again(self, run: _TurnRun) -> None:
        """Say at the end of a compacted conversation what the compaction removed of the turn's
        notes, as things are now."""
        ctx = run.exec_ctx
        files = await self._read_working_memory(
            run.session_id, ctx.active_repository if ctx is not None else ""
        )
        parts = present_state(run.context_parts, ctx, files, run.conversation)
        run.conversation.append(
            after_compaction(parts, run.conversation, _turn_number(ctx), run.sticky_notes)
        )
        await self._flush_transcript(run.session_id, run.org_id, run.conversation)

    @staticmethod
    def _redactions() -> tuple[Redact | None, Redact | None]:
        """How this turn redacts what it stores: tool arguments, and the model's prose."""
        ctx = current_execution_ctx.get()
        callbacks = ctx.callbacks if ctx else None
        if callbacks is None:
            return None, None
        return callbacks.redact_tool_output, callbacks.redact_prose

    async def _record_checkpoint(
        self,
        session_id: str,
        org_id: str,
        result: CompactionResult,
        conversation: list[ChatMessage],
    ) -> None:
        """Keep the compacted conversation as it is sent from now on: whoever reads the log next
        (another replica, a restart) continues the same request."""
        if self.transcript_store is None or self.compaction_store is None:
            return
        if isinstance(conversation, RecordingList) and conversation.pending:
            return  # the log lacks the latest messages: a checkpoint past its end would hide them
        redact, redact_prose = self._redactions()
        summary = redacted_for_checkpoint(
            ChatMessage(role="user", content=result.summary), None, redact_prose
        ).content
        try:
            latest_seq = await self.transcript_store.latest_seq(session_id, org_id)
            await self.compaction_store.record_compaction(
                CompactionCheckpoint(
                    id=f"cmp_{uuid.uuid4().hex[:24]}",
                    session_id=session_id,
                    org_id=org_id,
                    boundary_seq=latest_seq or 0,
                    summary=summary,
                    summary_status=result.summary_status or "legacy",
                    compacted_messages=[
                        redacted_for_checkpoint(message, redact, redact_prose)
                        for message in result.kept
                    ],
                    tokens_before=result.tokens_before,
                    tokens_after=result.tokens_after,
                    created_at=int(time.time()),
                )
            )
        except Exception:
            logger.exception("Failed to record compaction checkpoint for %s", session_id)

    async def _record_and_emit_compaction(self, run: _TurnRun, result: CompactionResult) -> None:
        await self._record_checkpoint(run.session_id, run.org_id, result, run.conversation)
        await self._emit(
            run,
            "context_compacted",
            {
                "tokens_before": result.tokens_before,
                "tokens_after": result.tokens_after,
                "compacted_messages_count": result.compacted_count,
                "summary": result.summary,
                "summary_status": result.summary_status or "legacy",
            },
        )

    def sandbox_tools(self) -> frozenset[str]:
        """The tools an agent without a sandbox does not get."""
        return self._registry.sandbox_tools()

    def _denied_for(
        self, denied_tools: frozenset[str] | None, policy: TurnPolicy | None
    ) -> frozenset[str]:
        """The transport's denied tools, plus the tools the agent's switches leave out."""
        denied = denied_tools or frozenset()
        policy = policy or TurnPolicy()
        if not policy.sandbox_enabled:
            denied |= self._registry.sandbox_tools()
        return denied | switched_off_tools(policy)

    def _allowed_tools(self, whitelisted_tools: list[str] | None) -> list[ToolDefinition]:
        """Every tool the turn may use, loaded or not."""
        ctx = current_execution_ctx.get()
        denied = ctx.denied_tools if ctx is not None else frozenset()
        all_tools = [
            with_role_enum(t, self.subagent_runner.roles()) if t.name in DELEGATION_TOOLS else t
            for t in self._registry.get_tool_definitions()
            if t.name not in denied
        ]
        if whitelisted_tools is None or "*" in whitelisted_tools:
            return all_tools
        listed = with_companions(whitelisted_tools)
        allowed = [tool for tool in all_tools if tool.name in listed]
        loading = ctx.policy.tool_loading if ctx is not None else None
        needed = {"load_guidance"}  # already out of ``all_tools`` for a turn without guidance
        if loading is not None and deferred_names(
            allowed, loading, self._registry.enabled_for_this_turn
        ):
            # A deferred tool is only usable through the loading tools, whatever the agent's list says.
            needed |= LOADING_TOOLS
        if ctx is not None and ctx.plan_mode:
            needed.add("exit_plan_mode")
        if self._registry.enabled_for_this_turn("deliver"):
            needed.add("deliver")
        # An agent's list never takes away what a platform gate sends it to (ESSENTIAL_TOOLS).
        allowed += [
            t
            for t in all_tools
            if t.name not in listed
            and (t.name in needed & ESSENTIAL_TOOLS or self._registry.granted(t.name))
        ]
        return allowed

    def _tools_for_request(self, whitelisted_tools: list[str] | None) -> list[ToolDefinition]:
        """The definitions a request carries: allowed tools, without deferred unloaded ones.

        A loaded tool goes at the end, so the definitions before it stay cached; the system
        prompt and the conversation, which come after the tools, are read again. That is why
        only MCP tools are deferred, unless the window is small (tool_loading.py).
        """
        allowed = self._allowed_tools(whitelisted_tools)
        ctx = current_execution_ctx.get()
        if ctx is None or not ctx.deferred_tools:
            return [t for t in allowed if not self._registry.is_deferred(t.name)]

        allowed_map = {t.name: t for t in allowed}
        base_tools = [t for t in allowed if t.name not in ctx.deferred_tools]
        base_names = {t.name for t in base_tools}
        appended_tools = [
            allowed_map[name]
            for name in getattr(ctx, "loaded_tools_order", [])
            if name in allowed_map and name not in base_names
        ]
        return [*base_tools, *appended_tools]

    def _defer_tools(
        self,
        exec_ctx: ExecutionContext,
        whitelisted_tools: list[str] | None,
        system_prompt: str | None,
        system_prompt_parts: SystemPrompt | None,
        model: str,
    ) -> tuple[str | None, SystemPrompt | None]:
        """Decide which allowed tools wait for ``load_tools`` and list them in the prompt.

        The list names every deferred tool, loaded or not, so the prompt does not change as the
        agent loads tools.
        """
        loading = loading_for_window(
            exec_ctx.policy.tool_loading,
            self._allowed_tools(whitelisted_tools),
            model,
            self.context_manager.figures(model, exec_ctx.policy.generation)["context_limit"],
        )
        exec_ctx.policy = replace(exec_ctx.policy, tool_loading=loading)
        allowed = self._allowed_tools(whitelisted_tools)
        deferred = deferred_names(allowed, loading, self._registry.enabled_for_this_turn)
        exec_ctx.deferred_tools = deferred
        exec_ctx.loaded_tools = set(loading.loaded) & deferred
        exec_ctx.loaded_tools_order = [n for n in loading.loaded if n in deferred]
        self._settle_guidance(exec_ctx, allowed)
        self._settle_skills(exec_ctx)
        listed = "".join(
            (
                catalogue(deferred),
                render_index(exec_ctx.guidance_by_server.values()),
            )
        )
        if not listed:
            return system_prompt, system_prompt_parts
        if system_prompt_parts is not None:
            return system_prompt, dataclasses.replace(
                system_prompt_parts, stable=f"{system_prompt_parts.stable}\n{listed}"
            )
        return f"{system_prompt or ''}\n{listed}".strip(), None

    def _settle_guidance(self, exec_ctx: ExecutionContext, allowed: list[ToolDefinition]) -> None:
        """Which MCP servers have guidance, and which of it the turn starts with.

        Guidance for servers the turn cannot use is left out; a turn with none loses the
        ``load_guidance`` tool too, so servers without guidance cost no tokens at all.
        """
        guidance = exec_ctx.policy.mcp_guidance
        reachable = servers_of_tools(t.name for t in allowed)
        exec_ctx.guidance_by_server = {
            g.server: g for g in guidance.servers if g.server in reachable
        }
        if not exec_ctx.guidance_by_server:
            exec_ctx.denied_tools = exec_ctx.denied_tools | {"load_guidance"}
            return
        usable = dataclasses.replace(guidance, servers=tuple(exec_ctx.guidance_by_server.values()))
        loaded = servers_of_tools(
            [t.name for t in allowed if t.name not in exec_ctx.deferred_tools]
            + list(exec_ctx.loaded_tools)
        )
        exec_ctx.guidance_in_effect = in_effect_at_turn_start(usable, loaded)

    @staticmethod
    def _settle_skills(exec_ctx: ExecutionContext) -> None:
        """The skills the turn starts with: those the session put in effect and can still use."""
        chosen = skills_at_turn_start(exec_ctx.policy.skills)
        exec_ctx.skill_texts = dict(chosen)
        exec_ctx.skills_in_effect = {name: exec_ctx.policy.skills.read[name] for name in chosen}

    @staticmethod
    def _bounded_observation_summary(
        conversation: list[ChatMessage], max_items: int = 6, max_chars: int = 400
    ) -> str:
        """Compact digest of the latest tool observations, for a deterministic fallback answer."""
        observations = [m.content for m in conversation if m.role == "tool" and m.content]
        blocks = []
        for index, text in enumerate(observations[-max_items:], start=1):
            snippet = " ".join(str(text).split())[:max_chars]
            if snippet:
                blocks.append(f"{index}. {snippet}")
        return "\n".join(blocks)

    async def _synthesize_final_answer(self, run: _TurnRun) -> str:
        """Force a plain-text final answer, retrying then falling back deterministically.

        Called both when the turn budget is exhausted and after a mid-turn error. The
        provider is given ``tool_choice="none"`` so a tool-happy model cannot answer with
        yet another tool call, and an empty completion is never reported as success.
        """

        async def _attempt() -> str:
            self._say_notes(run)
            messages = await self._prepare_dispatch_messages_async(
                run.react_model, run.seed_messages, run.conversation, run.whitelisted_tools, run=run
            )
            reply = await self._stream_model_step(
                run.session_id,
                with_cache_breakpoints(messages),
                run.event_queue,
                model=run.react_model,
                # The turn's own tools: an agent's list still holds, and the prefix stays cached.
                whitelisted_tools=run.whitelisted_tools,
                role="react",
                tool_choice="none",
            )
            text = reply.text.strip()
            if text and reply.finish_reason in CUT_REASONS:
                return text + cut_answer_note(reply.finish_reason)
            return text

        text = await _attempt()
        if text:
            return text

        run.next_notes.append(
            "Your previous response was empty or attempted a tool call. Respond now "
            "with PLAIN TEXT ONLY: a complete, direct final answer to the user's "
            "request, using the information already gathered. Do not call any tool."
        )
        text = await _attempt()
        if text:
            return text

        # Deterministic fallback so the turn never completes with a blank answer.
        observations = self._bounded_observation_summary(run.conversation)
        fallback = (
            f"I reached the {run.turn_limit}-step limit before producing a final answer. "
            "Here is what I gathered so far:\n\n" + (observations or "(no tool observations)")
        )
        await run.event_queue.put(
            AgentEvent(
                event_type="thought",
                session_id=run.session_id,
                payload={"delta": fallback, "is_reasoning": False},
            )
        )
        return fallback

    async def _run_react_cycle(
        self,
        session_id: str,
        user_message: str,
        event_queue: asyncio.Queue[AgentEvent | None],
        model: str | None = None,
        system_prompt: str | None = None,
        system_prompt_parts: SystemPrompt | None = None,
        whitelisted_tools: list[str] | None = None,
        exec_ctx: ExecutionContext | None = None,
        max_turns: int | None = None,
        attachments: list[AttachmentRef] | None = None,
        model_router: ModelRouterProtocol | None = None,
        synthetic_prompt: bool = False,
    ) -> None:
        if exec_ctx is not None:
            current_execution_ctx.set(exec_ctx)
        run = await self._begin_turn_run(
            session_id=session_id,
            user_message=user_message,
            event_queue=event_queue,
            model=model,
            system_prompt=system_prompt,
            system_prompt_parts=system_prompt_parts,
            whitelisted_tools=whitelisted_tools,
            exec_ctx=exec_ctx,
            max_turns=max_turns,
            attachments=attachments,
            model_router=model_router,
            synthetic_prompt=synthetic_prompt,
        )
        self._live_turns.add(session_id)
        try:
            await self._drive_turn(run, user_message, synthetic_prompt=synthetic_prompt)
        except asyncio.CancelledError:
            if run.is_stopped:
                run.conversation.append(stopped_message(_take_partial_reply(run.exec_ctx)))
            raise
        except Exception as err:
            await self._fail_turn(run, err)
        finally:
            await self._return_untaken_steering(run)
            end_attachments(run.conversation)
            await self._settle_conversation(run.session_id, run.org_id, run.conversation)
            self._evict_idle_sessions()

    async def _begin_turn_run(
        self,
        *,
        session_id: str,
        user_message: str,
        event_queue: asyncio.Queue[AgentEvent | None],
        model: str | None,
        system_prompt: str | None,
        system_prompt_parts: SystemPrompt | None,
        whitelisted_tools: list[str] | None,
        exec_ctx: ExecutionContext | None,
        max_turns: int | None,
        attachments: list[AttachmentRef] | None,
        model_router: ModelRouterProtocol | None,
        synthetic_prompt: bool = False,
    ) -> _TurnRun:
        """Resolve the models, load the conversation and compose the seed messages."""
        effective_model = model or self.default_model
        # The ReAct loop (and every synthesis/failure step) runs on the routing table's
        # "react" model; under balanced/economy modes this can differ from the base model.
        react_model = (
            model_router.model_for("react") if model_router is not None else effective_model
        )
        # Session history holds *conversation only*. The system prompt is composed
        # fresh on every dispatch so its cacheable prefix stays byte-stable while
        # the volatile suffix (thread context, telemetry) may change per turn.
        org_id = exec_ctx.tenant_org_id if exec_ctx is not None else "default_org"
        conversation = await self._conversation_for(session_id, org_id)
        # A previous turn may have been cut off between a tool call and its result.
        conversation[:] = repair_tool_pairs(conversation)
        seed_messages = self._build_seed_messages(system_prompt_parts, system_prompt)
        # Recall happens once at turn start. Memories are written over time, so they belong with
        # the turn's note, never in the cached prefix.
        recall_prompt = (
            latest_person_request(conversation) or user_message
            if synthetic_prompt
            else user_message
        )
        memories = await self._registry.build_memory_context(recall_prompt)
        shared = exec_ctx is not None and exec_ctx.others_spoke
        workspace = await self._registry.build_workspace_context()
        files = [] if synthetic_prompt else list(attachments or [])
        context_parts = {
            **prompt_parts(system_prompt_parts),
            SHARED_MEMORIES if shared else OWN_MEMORIES: (
                memories if isinstance(memories, str) else ""
            ),
            "workspace_context": workspace if isinstance(workspace, str) else "",
            **attachment_parts(files),
        }
        return _TurnRun(
            session_id=session_id,
            org_id=org_id,
            conversation=conversation,
            seed_messages=seed_messages,
            react_model=react_model,
            turn_limit=max_turns if max_turns is not None else self.max_turns,
            event_queue=event_queue,
            whitelisted_tools=whitelisted_tools,
            exec_ctx=exec_ctx,
            attachments=files,
            context_parts=context_parts,
        )

    async def _open_turn(self, run: _TurnRun, user_message: str, automatic: bool) -> bool:
        """Write what opens the turn: the request, then the note of the session's present state.
        ``False`` when the turn must not run."""
        ctx = run.exec_ctx
        request = await self._request(
            user_message, run.react_model, automatic, ctx, run.attachments, run.session_id
        )
        run.conversation.append(request)
        if not await self._opened(run.session_id, run.org_id, run.conversation, ctx):
            return False
        files = await self._read_working_memory(
            run.session_id, ctx.active_repository if ctx is not None else ""
        )
        parts = present_state(run.context_parts, ctx, files, run.conversation)
        if note := context_note(parts, run.conversation, _turn_number(ctx)):
            run.conversation.append(note)
        return True

    @staticmethod
    def _say_notes(run: _TurnRun) -> None:
        """Add what the platform has to say before the next request to the conversation."""
        notes, run.next_notes = run.next_notes, []
        if notes:
            run.conversation.append(reminder(notes, _turn_number(run.exec_ctx)))

    @staticmethod
    def _show_step_results(run: _TurnRun) -> None:
        """Add what the step's tools put before the model beside their results: the instructions
        they brought into effect (MCP guidance, a cloned repository's), the images they opened."""
        ctx = run.exec_ctx
        if ctx is None:
            return
        parts = take_pending(ctx)
        run.context_parts.update(lasting(parts))
        if note := added_note(parts, run.conversation, _turn_number(ctx)):
            run.conversation.append(note)
        if ctx.turn_images:
            run.conversation.append(image_note(ctx.turn_images, _turn_number(ctx)))
            ctx.turn_images.clear()

    async def _emit(self, run: _TurnRun, event_type: str, payload: dict[str, Any]) -> None:
        await run.event_queue.put(
            AgentEvent(event_type=event_type, session_id=run.session_id, payload=payload)
        )

    def _context_status_payload(self, run: _TurnRun) -> dict[str, Any]:
        exec_ctx = run.exec_ctx
        generation = exec_ctx.policy.generation if exec_ctx else GenerationParams()
        measured = exec_ctx.measured_prompt_tokens if exec_ctx else 0
        return {
            **self.context_manager.figures(run.react_model, generation),
            "context_tokens": measured or self._estimated_tokens(run),
        }

    def _estimated_tokens(self, run: _TurnRun) -> int:
        """The next request as the thresholds count it, before a provider has measured one."""
        tools = self._tools_for_request(run.whitelisted_tools)
        overhead = self._overhead_figures(run.react_model, run.seed_messages, tools)
        return overhead["overhead_tokens"] + request_tokens(run.react_model, run.conversation)

    async def _emit_status(
        self,
        run: _TurnRun,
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
        if run is not None and run.react_model:
            payload.update(self._context_status_payload(run))
        if run is not None:
            # The model call the turn is on, counted from 1, for the live progress line.
            payload.setdefault("step", run.step + 1)
        await self._emit(run, "status", payload)

    async def _drive_turn(
        self, run: _TurnRun, user_message: str, synthetic_prompt: bool = False
    ) -> None:
        """Run ReAct steps until the model answers, the user cancels or the budget ends."""
        if not await self._open_turn(run, user_message, synthetic_prompt):
            return
        await self._emit_status(run, OrchestratorState.RUNNING, "running", "Thinking...")

        # Nudge the model to converge before the hard cap so the final answer is
        # written within budget rather than forced out at the wall (spec 8.1.2). Without a cap
        # there is nothing to converge towards: the turn runs until the model answers.
        limited = run.turn_limit != NO_STEP_LIMIT
        soft_warn_at = max(1, run.turn_limit - max(1, run.turn_limit // 5)) if limited else -1
        for step in range(run.turn_limit) if limited else itertools.count():
            if run.is_stopped:
                self._session_states[run.session_id] = OrchestratorState.CANCELLED.value
                run.conversation.append(stopped_message(""))
                return
            if await self._react_step(run, step, soft_warn_at):
                return
        await self._synthesize_after_budget(run)

    def is_running(self, session_id: str) -> bool:
        """Whether a turn of ``session_id`` runs in this process."""
        return session_id in self._live_turns or (
            self.harness is not None and self.harness.is_running(session_id)
        )

    def withdraw_steering(self, session_id: str, message_id: str) -> None:
        """Drop a steering message the turn has not taken yet (the person withdrew it)."""
        if self.harness is not None:
            self.harness.withdraw_steering(session_id, message_id)
        pending = self._steering.get(session_id)
        if pending:
            self._steering[session_id] = [m for m in pending if m.message_id != message_id]

    def steer(self, session_id: str, message: SteeringMessage) -> bool:
        if self.harness is not None and self.harness.is_running(session_id):
            return self.harness.steer(session_id, message)
        if session_id not in self._live_turns:
            return False
        given = self._steered.setdefault(session_id, set())
        if message.message_id and message.message_id in given:
            return True
        given.add(message.message_id or "")
        self._steering.setdefault(session_id, []).append(message)
        return True

    async def _take_steering(self, run: _TurnRun) -> None:
        """Add what the person sent during the turn to the conversation, before the next step."""
        taken = self._steering.pop(run.session_id, [])
        for message in taken:
            if run.exec_ctx is not None:
                run.exec_ctx.message_taken()
                if message.author_user_id not in (None, run.exec_ctx.tenant_user_id):
                    run.exec_ctx.others_spoke = True
            content = await self._as_read(
                message.content, run.session_id, run.react_model, run.exec_ctx
            )
            run.conversation.append(
                ChatMessage(
                    role="user",
                    content=content,
                    author_user_id=message.author_user_id,
                    name="user_steering",
                    turn=_turn_number(run.exec_ctx),
                )
            )
            await self._emit(run, "user_steer", _steering_payload(message))
        if taken:
            await self._flush_transcript(run.session_id, run.org_id, run.conversation)

    async def _return_untaken_steering(self, run: _TurnRun) -> None:
        """Messages that arrived as the turn ended: the host starts them as the next turn."""
        self._live_turns.discard(run.session_id)
        self._steered.pop(run.session_id, None)
        untaken = self._steering.pop(run.session_id, [])
        if untaken:
            await self._emit(
                run, "steering_untaken", {"messages": [_steering_payload(m) for m in untaken]}
            )

    async def _react_step(self, run: _TurnRun, step: int, soft_warn_at: int) -> bool:
        """One model call and the tools it asked for; True once the turn is complete."""
        run.step = step
        await self._take_steering(run)
        if step == soft_warn_at:
            run.stand(
                f"Budget notice: {run.turn_limit - step} of {run.turn_limit} reasoning "
                "steps remain. Begin converging now - stop opening new lines of "
                "investigation and be ready to deliver a complete final answer."
            )
        if reminder := stale_notice(run.conversation):
            run.next_notes.append(reminder)
        may_edit = (
            run.exec_ctx is not None
            and not run.exec_ctx.plan_mode
            and bool(run.exec_ctx.active_repository)
        )
        if pace := pace_notice(run.conversation, may_edit=may_edit):
            run.next_notes.append(pace)
        reply = await self._model_step_within_window(run)
        run.step_costs.append(reply.cost_usd)
        run.cumulative_cost_usd += reply.cost_usd
        if run.exec_ctx is not None:
            # Subagents spend during the parent's tool calls: their cost counts against the
            # turn's cap like the parent's own steps.
            run.exec_ctx.turn_spend.parent_usd += reply.cost_usd
            run.cumulative_cost_usd += run.exec_ctx.turn_spend.take_unreported()
        cost_cap = run.exec_ctx.policy.max_turn_cost_usd if run.exec_ctx else None
        if cost_cap is not None and run.cumulative_cost_usd >= cost_cap:
            logger.warning(
                "Turn cost limit ($%.2f) reached in %s; stopping at step boundary",
                cost_cap,
                run.session_id,
            )
            return await self._end_at_cost_limit(run, reply, cost_cap)
        tool_calls, cut = split_truncated(reply.tool_calls, reply.finish_reason)
        # Beside real calls, call markup in the text is a provider's leftover, not something
        # the model said: kept, it showed as a step's intent and reached the answer.
        assistant_text = (
            strip_leaked_calls(reply.text)
            if tool_calls and contains_leaked_calls(reply.text)
            else reply.text
        )
        if not cut:
            run.cut_retries = 0
        else:
            logger.warning("A reply in %s was cut off at the token limit", run.session_id)
            if not tool_calls:
                return await self._handle_cut_calls(run, cut)
            run.cut_retries = 0
            run.next_notes.append(truncation_notice(cut))
        if not tool_calls and contains_leaked_calls(assistant_text):
            return await self._handle_leaked_calls(run, assistant_text)
        if not tool_calls and not (assistant_text or "").strip():
            return await self._handle_empty_reply(run, reply.finish_reason)
        if not tool_calls:
            return await self._complete_text_step(run, step, reply, assistant_text)
        run.empty_retries = run.leak_retries = 0
        await self._emit_status(
            run, OrchestratorState.RUNNING, "running", describe_step(tool_calls)
        )
        await self.dispatcher.execute_tool_calls(
            run.session_id,
            tool_calls,
            run.event_queue,
            run.conversation,
            text=assistant_text,
            reasoning=reply.reasoning,
            reasoning_blocks=reply.reasoning_blocks,
            record=lambda result: self._write_ahead(run, result),
        )
        return await self._after_tool_calls(run, tool_calls)

    async def _write_ahead(self, run: _TurnRun, result: ChatMessage | None) -> None:
        """Write a step's calls before they run (``None``), and each result as it arrives: a
        server that stops in between leaves a log that says which calls had begun."""
        conversation = run.conversation
        if self.transcript_store is None or not isinstance(conversation, RecordingList):
            return
        async with run.writing:  # parallel calls end together, and the log numbers its messages
            await self._flush_transcript(run.session_id, run.org_id, conversation)
            if result is None or conversation.pending:
                return  # the calls themselves could not be written: a result alone is no use
            ahead = RecordingList()
            ahead.append(result)
            await self._flush_transcript(run.session_id, run.org_id, ahead)
            if not ahead.pending:
                conversation.written_ahead(result)

    async def _end_at_cost_limit(self, run: _TurnRun, reply: _ModelReply, limit: float) -> bool:
        """End the turn at its cost limit: with its answer when it has just given one, else saying
        what stopped it and what was left undone."""
        said = strip_leaked_calls(reply.text)
        finished = is_finished_answer(said, reply.tool_calls)
        if run.draft_answer:
            said = merge_verified_answers(run.draft_answer, said) if said else run.draft_answer
            run.draft_answer = None
        content = said
        if not finished:
            content = cost_limit_message(limit, run.cumulative_cost_usd, said, reply.tool_calls)
            await self._emit_answer_text(
                run.session_id, run.event_queue, content.removeprefix(said.strip())
            )
        run.conversation.append(
            ChatMessage(
                role="assistant",
                content=content,
                reasoning=(reply.reasoning or None) if finished else None,
                reasoning_blocks=(reply.reasoning_blocks or None) if finished else None,
            )
        )
        self._session_states[run.session_id] = OrchestratorState.COMPLETED.value
        await self._emit(run, "answer", {"content": content})
        await self._emit_status(
            run,
            OrchestratorState.COMPLETED,
            "completed",
            "Turn complete." if finished else f"Turn cost limit (${limit:.2f}) reached.",
            **({} if finished else {"outcome": COST_LIMIT_STATUS}),
        )
        return True

    async def _complete_text_step(
        self, run: _TurnRun, step: int, reply: _ModelReply, assistant_text: str
    ) -> bool:
        """Handle a model step that returned text without tool calls; True once the turn ends."""
        cut = reply.finish_reason in CUT_REASONS
        if cut and run.continuations < MAX_CONTINUATIONS and not run.on_last_step(step):
            await self._continue_cut_answer(run, reply, assistant_text)
            return False
        if (
            not run.on_last_step(step)
            and is_dangling_tool_preface(assistant_text)
            and run.empty_retries < MAX_EMPTY_RETRIES
        ):
            run.empty_retries += 1
            logger.warning(
                "Model %s stopped after a tool preface in %s (retry %d)",
                run.react_model,
                run.session_id,
                run.empty_retries,
            )
            await self._emit_status(
                run,
                OrchestratorState.RUNNING,
                "running",
                "Continuing...",
                discard_partial=True,
            )
            run.next_notes.append(dangling_preface_notice())
            self._record_toolless_continuation(run)
            return False
        run.empty_retries = 0
        part = assistant_text + cut_answer_note(reply.finish_reason) if cut else assistant_text
        assistant_text = join_parts(run.answer_parts, part)
        run.answer_parts, run.continuations = [], 0
        if run.draft_answer:
            assistant_text = merge_verified_answers(run.draft_answer, assistant_text)
            run.draft_answer = None
        run.conversation.append(
            ChatMessage(
                role="assistant",
                content=part,
                reasoning=reply.reasoning or None,
                reasoning_blocks=reply.reasoning_blocks or None,
            )
        )
        if self._reopen_for_unasked_decision(run, step, assistant_text):
            await self._flush_transcript(run.session_id, run.org_id, run.conversation)
            return False
        # Check verification gate, but never reject on the final step so the substantive answer
        # is never lost to budget exhaustion. Note: unfinished checklist items do not block turn
        # completion across turns (checklists are scratchpads, not blockers).
        if (
            not run.verification_reminded
            and not run.on_last_step(step)
            # Without a sandbox there is nothing to run.
            and (run.exec_ctx is None or run.exec_ctx.policy.sandbox_enabled)
            and (reminder := verification_gate_notice(run.conversation))
        ):
            run.verification_reminded = True
            run.draft_answer = assistant_text
            await self._emit(run, ANSWER_KEPT, {})
            run.next_notes.append(reminder)
            self._record_toolless_continuation(run)
            await self._flush_transcript(run.session_id, run.org_id, run.conversation)
            return False
        self._session_states[run.session_id] = OrchestratorState.COMPLETED.value
        await self._emit(run, "answer", {"content": assistant_text})
        await self._emit_status(run, OrchestratorState.COMPLETED, "completed", "Turn complete.")
        return True

    def _reopen_for_unasked_decision(self, run: _TurnRun, step: int, answer: str) -> bool:
        """Send an answer that ends on an open choice back once, to ask it with ``ask_question``.

        Only when someone can answer this turn's questions and the agent may ask them; never on
        the last step, where the answer must stand.
        """
        if run.decision_reminded or run.on_last_step(step):
            return False
        if self._registry._turn_callback("question") is None:
            return False
        if not any(t.name == "ask_question" for t in self._allowed_tools(run.whitelisted_tools)):
            return False
        reminder = unasked_decision_notice(answer)
        if reminder is None:
            return False
        run.decision_reminded = True
        run.next_notes.append(reminder)
        self._record_toolless_continuation(run)
        return True

    @staticmethod
    def _record_toolless_continuation(run: _TurnRun) -> None:
        if mono_det := run.progress_tracker.record_monologue_step(has_tool_calls=False):
            run.next_notes.append(mono_det.suggested_nudge)

    async def _after_tool_calls(self, run: _TurnRun, tool_calls: dict[int, dict[str, Any]]) -> bool:
        """Record a step's tool results; True when a ``wait_for`` ended the turn."""
        run.progress_tracker.record_monologue_step(has_tool_calls=True)
        await self._process_tool_results_progress(run, tool_calls)
        self._show_step_results(run)
        await self._flush_transcript(run.session_id, run.org_id, run.conversation)
        if self._wait_registered(run, tool_calls):
            self._session_states[run.session_id] = OrchestratorState.WAITING.value
            await self._emit_status(
                run,
                OrchestratorState.WAITING,
                "waiting",
                "Turn entered waiting state for external condition.",
            )
            return True
        return False

    @staticmethod
    def _wait_registered(run: _TurnRun, tool_calls: dict[int, dict[str, Any]]) -> bool:
        """Whether this step registered a wait that will wake the session (and is reset).

        Without an execution context (tests driving the loop directly) any ``wait_for`` call
        counts, as it always did.
        """
        ctx = run.exec_ctx
        if ctx is None:
            return any(call.get("name") == "wait_for" for call in tool_calls.values())
        registered, ctx.wait_registered = ctx.wait_registered, False
        return registered

    async def _process_tool_results_progress(
        self,
        run: _TurnRun,
        tool_calls: dict[int, dict[str, Any]] | list[dict[str, Any]],
    ) -> None:
        """Inspect completed tool calls to detect failure and edit/revert loops."""
        calls_list = list(tool_calls.values()) if isinstance(tool_calls, dict) else list(tool_calls)
        sigs: list[tuple[str, str]] = []
        mutated_before = run.progress_tracker._mutations_count
        for call in calls_list:
            name = str(call.get("name") or (call.get("function") or {}).get("name") or "")
            if not name:
                continue
            raw_args = str(
                call.get("arguments") or (call.get("function") or {}).get("arguments") or "{}"
            )
            sigs.append((name, raw_args))
            result_msg = next(
                (
                    m
                    for m in reversed(run.conversation)
                    if m.role == "tool" and m.tool_call_id == call.get("id")
                ),
                None,
            )
            res_content = (result_msg.content or "") if result_msg else ""
            detection = self._check_progress_loop(run, name, raw_args, res_content)
            if detection is not None:
                if detection.level == 1:
                    run.next_notes.append(detection.suggested_nudge)
                elif detection.level == 2:
                    await self._handle_progress_decision(run, detection)
                    return
        step_mutated = run.progress_tracker._mutations_count != mutated_before
        if sigs and (
            sig_det := run.progress_tracker.record_step_signature(sigs, mutated=step_mutated)
        ):
            if sig_det.level == 1:
                run.next_notes.append(sig_det.suggested_nudge)
            elif sig_det.level == 2:
                await self._handle_progress_decision(run, sig_det)

    def _check_progress_loop(
        self, run: _TurnRun, name: str | None, raw_args: str, output: str
    ) -> LoopDetectionResult | None:
        if not name:
            return None
        try:
            args = json.loads(raw_args) if isinstance(raw_args, str) and raw_args.strip() else {}
        except Exception:
            args = {}

        if name == "bash_exec":
            cmd = str(args.get("command", ""))
            code = exit_code(name, output) or int(refused(name, output))
            return run.progress_tracker.record_command(cmd, code)

        if name in ("file_edit", "file_write", "apply_patch"):
            content = str(
                args.get("content")
                or args.get("replacement_block")
                or args.get("patch")
                or args.get("diff")
                or args.get("patch_content")
                or output
            )
            before = str(args["target_block"]) if args.get("target_block") else None
            found = [
                run.progress_tracker.record_file_edit(path, content, before_content=before)
                for path in edited_paths(name, args)
            ]
            return next((result for result in found if result), None)

        return None

    async def _handle_progress_decision(self, run: _TurnRun, res: LoopDetectionResult) -> None:
        """Present an interactive decision card when progress is stuck in a loop."""
        mode = run.exec_ctx.policy.permission_mode if run.exec_ctx and run.exec_ctx.policy else ""
        if mode != "ask":
            # Only a session that asked to approve actions is paused for a person: autonomous
            # sessions run for hours unattended, and a question there parks the agent until
            # someone happens to look. They get the warning and change course themselves.
            run.next_notes.append(
                f"[Progress warning: {res.reason} Stop repeating what has not worked: diagnose "
                "the cause or take another approach, and if you are blocked say so in your "
                "answer.]"
            )
            return

        question_text = (
            res.question_text or "The task appears stuck. How would you like to proceed?"
        )
        options = res.options or ["Try a different approach", ABORT_TURN]
        question_id = f"q_loop_{uuid.uuid4().hex[:8]}"
        q_obj = InteractiveQuestion(
            question_id=question_id,
            question_text=question_text,
            options=options,
            is_multi_select=False,
            default_recommended_option=options[0],
        )
        wait_event = asyncio.Event()
        self.gates.register_question(question_id, run.session_id, wait_event, q_obj)
        self._session_states[run.session_id] = OrchestratorState.PAUSED_FOR_INPUT.value
        await run.event_queue.put(
            AgentEvent(
                event_type="interactive_question",
                session_id=run.session_id,
                payload=asdict(q_obj),
            )
        )
        answered = False
        try:
            await self._wait_for_human(wait_event)
            answered = True
        finally:
            answer = self.gates.forget_question(question_id)
            self._close_to_others(question_id, run.exec_ctx)
            run.event_queue.put_nowait(gate_settled(run.session_id, question_id, answered))

        self._session_states[run.session_id] = OrchestratorState.RUNNING.value
        selected_options, custom_text = answer
        chosen = (
            selected_options[0] if selected_options else (custom_text or "Try a different approach")
        )
        # The option itself, never words in a free answer ("do not abort, try the other flag").
        if chosen in ABORT_OPTIONS:
            if run.exec_ctx is not None and run.exec_ctx.callbacks.stop is not None:
                run.exec_ctx.callbacks.stop.mark()
            run.next_notes.append(
                "The user requested to abort this turn due to repeated loop detection."
            )
        else:
            run.next_notes.append(
                f"[User Direction: {chosen}. Stop repeating the previous action and change strategy.]"
            )

    async def _model_step_within_window(self, run: _TurnRun) -> _ModelReply:
        try:
            return await self._model_step(run)
        except ContextWindowExceededError:
            # The estimate was short of the provider's count: compact now and try once more.
            refused_at = self._estimated_tokens(run)
            run.observed_window = int(refused_at * OBSERVED_WINDOW_RATIO)
            logger.warning(
                "Context window exceeded in %s at about %d tokens; compacting",
                run.session_id,
                refused_at,
            )
        try:
            return await self._model_step(run, force_compaction=True)
        except ContextWindowExceededError as err:
            raise ContextWindowExceededError(
                f"The conversation does not fit the context window of {run.react_model}: refused "
                f"at about {refused_at:,} tokens, and still at {self._estimated_tokens(run):,} "
                "once compacted. Choose a model with a larger window and send your message "
                f"again. ({err})"
            ) from err

    async def _model_step(self, run: _TurnRun, force_compaction: bool = False) -> _ModelReply:
        """Build one ReAct request (notes, hygiene) and stream the model's reply."""
        self._say_notes(run)
        messages = await self._prepare_dispatch_messages_async(
            run.react_model,
            run.seed_messages,
            run.conversation,
            whitelisted_tools=run.whitelisted_tools,
            force_compaction=force_compaction,
            run=run,
        )
        reply = await self._stream_model_step(
            run.session_id,
            with_cache_breakpoints(messages),
            run.event_queue,
            model=run.react_model,
            whitelisted_tools=run.whitelisted_tools,
            role="react",
        )
        if reply.asked_with is not None:
            run.conversation.append(replace(reply.asked_with, turn=_turn_number(run.exec_ctx)))
        return reply

    async def _handle_leaked_calls(self, run: _TurnRun, assistant_text: str) -> bool:
        """The model wrote tool calls as text: ask for a real call, or say so and stop.

        The markup is kept out of the conversation, so it neither confuses the next request nor
        reaches a person as an answer. Returns True once the turn is over.
        """
        if run.leak_retries < MAX_LEAK_RETRIES:
            run.leak_retries += 1
            logger.warning(
                "Model %s wrote tool calls as text in %s (retry %d)",
                run.react_model,
                run.session_id,
                run.leak_retries,
            )
            run.next_notes.append(LEAK_NOTICE)
            return False
        said = strip_leaked_calls(assistant_text)
        return await self._end_explained(run, said, LEAK_GIVE_UP)

    async def _continue_cut_answer(self, run: _TurnRun, reply: _ModelReply, part: str) -> None:
        """Keep the part of an answer that arrived, and ask for the rest."""
        run.continuations += 1
        run.answer_parts.append(part)
        run.conversation.append(
            ChatMessage(
                role="assistant",
                content=part,
                reasoning=reply.reasoning or None,
                reasoning_blocks=reply.reasoning_blocks or None,
            )
        )
        run.next_notes.append(CONTINUATION_NOTICE)
        await self._emit(run, ANSWER_KEPT, {})
        await self._flush_transcript(run.session_id, run.org_id, run.conversation)

    async def _handle_cut_calls(self, run: _TurnRun, cut: list[dict[str, Any]]) -> bool:
        """Every call of the reply was cut off: say how to do it, or after a few times stop."""
        if run.cut_retries >= MAX_CUT_RETRIES:
            return await self._end_explained(run, "", cut_calls_give_up(cut))
        run.next_notes.append(truncation_notice(cut, again=run.cut_retries))
        run.cut_retries += 1
        return False

    async def _end_explained(self, run: _TurnRun, said: str, explanation: str) -> bool:
        """End the turn on the platform's account of why it stops, after what was answered."""
        # What the person was already given: the parts of a cut answer, or the one before a check.
        answered = join_parts(run.answer_parts, said)
        if run.draft_answer:
            answered = merge_verified_answers(run.draft_answer, answered)
        answer = f"{answered}\n\n{explanation}".strip()
        await run.event_queue.put(
            AgentEvent(
                event_type="thought",
                session_id=run.session_id,
                payload={"delta": explanation, "is_reasoning": False},
            )
        )
        # The conversation already holds the earlier parts.
        content = f"{said}\n\n{explanation}".strip()
        run.conversation.append(ChatMessage(role="assistant", content=content))
        self._session_states[run.session_id] = OrchestratorState.COMPLETED.value
        await self._emit(run, "answer", {"content": answer})
        await self._emit_status(run, OrchestratorState.COMPLETED, "completed", "Turn complete.")
        return True

    async def _handle_empty_reply(self, run: _TurnRun, finish_reason: str | None) -> bool:
        """No text and no tool call: tell the model and continue, or explain and stop.

        Returns True once the turn is over. The empty reply is not kept in the conversation.
        """
        if run.empty_retries < MAX_EMPTY_RETRIES:
            run.empty_retries += 1
            logger.warning(
                "Model %s returned an empty reply in %s (finish_reason=%s, retry %d)",
                run.react_model,
                run.session_id,
                finish_reason,
                run.empty_retries,
            )
            remaining = (
                max(0, run.turn_limit - run.step) if run.turn_limit != NO_STEP_LIMIT else None
            )
            run.next_notes.append(empty_reply_notice(finish_reason, remaining_steps=remaining))
            return False
        explanation = (
            cut_answer_note(TRUNCATED).strip()
            if run.answer_parts
            else empty_reply_give_up(finish_reason, answered=bool(run.draft_answer))
        )
        return await self._end_explained(run, "", explanation)

    async def _synthesize_after_budget(self, run: _TurnRun) -> None:
        """The turn budget ran out while tools were still being dispatched: answer anyway."""
        limit = run.turn_limit
        await self._emit(
            run,
            "post_failure_synthesis",
            {
                "reason": f"Maximum turn limit reached ({limit} turns). Synthesizing final answer from gathered context.",
                "max_turns": limit,
                "turns_taken": limit,
            },
        )
        await self._emit_status(
            run,
            OrchestratorState.RUNNING,
            "running",
            f"Turn limit reached ({limit} turns). Synthesizing final answer...",
        )
        run.stand(
            f"The maximum allowed turn limit ({limit} turns) has been reached. "
            "Do NOT attempt to call any more tools in this turn. Based on all gathered "
            "investigation results, code readings, commands, and observations in the "
            "conversation so far, synthesize a comprehensive, clear, and direct final answer "
            "addressing the user's request."
        )
        text = await self._synthesize_final_answer(run)
        run.conversation.append(ChatMessage(role="assistant", content=text))
        self._session_states[run.session_id] = OrchestratorState.COMPLETED.value
        await self._emit_status(
            run,
            OrchestratorState.COMPLETED,
            "completed",
            "Turn complete (post-turn-budget synthesis).",
        )

    async def _fail_turn(self, run: _TurnRun, err: Exception) -> None:
        """Report the failure and, where tool results exist, salvage a partial answer."""
        self._session_states[run.session_id] = OrchestratorState.ERROR.value
        await self._emit_status(
            run,
            OrchestratorState.ERROR,
            "error",
            f"Turn execution error: {err}",
            error=str(err),
            # The platform's own refusal (a spend limit, a withdrawn credential) travels to the
            # host, which reports it as such; the host never publishes this key.
            **_failure_kind(err),
        )
        if partial := _take_partial_reply(run.exec_ctx).strip():
            # The person read it, so the next request holds it too.
            run.conversation.append(failed_message(partial))
        # A dead provider would fail the synthesis call too, so only other failures
        # (tool or protocol errors) attempt to salvage a partial answer.
        if isinstance(err, ModelExecutionError) or not any(
            m.role == "tool" for m in run.conversation
        ):
            return
        try:
            await self._emit(
                run,
                "post_failure_synthesis",
                {
                    "reason": f"Execution halted due to error: {err}. Synthesizing partial findings.",
                    "error": str(err),
                },
            )
            run.stand(
                f"An error occurred during turn execution: {err}. "
                "Do NOT call any tools in this turn. Synthesize the findings and progress "
                "gathered so far."
            )
            text = await self._synthesize_final_answer(run)
            run.conversation.append(ChatMessage(role="assistant", content=text))
        except Exception:
            pass

    async def submit_question_answer(
        self,
        session_id: str,
        question_id: str,
        selected_options: list[str],
        custom_text: str | None = None,
        by_other: bool = False,
    ) -> None:
        try:
            self.gates.submit_question_answer(
                session_id, question_id, selected_options, custom_text, by_other
            )
        except KeyError:
            relay = self.cluster_relay
            if relay is None or not await relay.forward_question(
                session_id, question_id, selected_options, custom_text, by_other
            ):
                raise

    def _close_to_others(self, question_id: str, ctx: ExecutionContext | None) -> None:
        """Someone else's answer steers the turn: the owner's personal memory is off for it."""
        if self.gates.take_answered_by_other(question_id) and ctx is not None:
            ctx.others_spoke = True

    async def submit_human_approval(
        self,
        session_id: str,
        action_id: str,
        approved: bool,
    ) -> None:
        try:
            self.gates.submit_human_approval(session_id, action_id, approved)
        except KeyError:
            relay = self.cluster_relay
            if relay is None or not await relay.forward_approval(session_id, action_id, approved):
                raise

    async def forget_conversation(self, session_id: str, *, propagate: bool = True) -> None:
        """Drop what this process, and unless this call came from a peer every other one, keeps
        of the conversation: its log was rewritten, so the next turn reads it again."""
        if propagate and self.cluster_relay is not None:
            await self.cluster_relay.broadcast_forget(session_id)
        self._session_histories.pop(session_id, None)
        self._log_states.pop(session_id, None)
        if self.harness is not None:
            await self.harness.close_session(session_id)

    async def cancel_turn(self, session_id: str, *, propagate: bool = True) -> None:
        """Stop the session's turns here and, unless this call came from a peer, everywhere.

        Every turn accepted so far stops, one still waiting or preparing included; one accepted
        later does not. The Stop is recorded first, so that no restart takes the work up again."""
        stopping = self.stops.of(session_id)
        if propagate:
            await self._record_and_relay_stop(session_id)
        self._session_states[session_id] = OrchestratorState.CANCELLED.value
        for stop in stopping:
            stop.stop()
        self.gates.cancel_session_gates(session_id)

    async def _record_and_relay_stop(self, session_id: str) -> None:
        """Neither may keep this replica from stopping: a failure is logged."""
        try:
            async with asyncio.timeout(STOP_RECORD_SECONDS):
                if self.record_stop is not None:
                    await self.record_stop(session_id)
        except Exception:
            logger.exception("The Stop of session %s could not be recorded", session_id)
        try:
            async with asyncio.timeout(STOP_RECORD_SECONDS):
                if self.cluster_relay is not None:
                    await self.cluster_relay.broadcast_cancel(session_id)
        except Exception:
            logger.exception("The Stop of session %s could not reach the peers", session_id)
