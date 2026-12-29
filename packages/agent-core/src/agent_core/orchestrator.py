"""Async ReAct Orchestrator implementing AgentOrchestratorProtocol: the story of a turn.

It accepts a turn, opens it (its request, then a note of the session's present state), drives its
steps (``react_loop.py``) until the model answers, the person stops it or its budget ends, and
leaves its conversation written. What a turn needs on the way is in modules of its own:
``conversations.py`` (the durable log and its cache), ``turn_requests.py`` (the model calls),
``tool_selection.py``, ``human_gates.py`` (questions and approvals) and ``steering.py``.
"""

import asyncio
import itertools
import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import asdict, dataclass, replace
from typing import Any, cast
from uuid import uuid4

from agent_core.context import (
    CompactionResult,
    ContextManager,
    ExecutionContext,
    current_execution_ctx,
    latest_person_request,
)
from agent_core.context_parts import attachment_parts, prompt_parts
from agent_core.conversations import ConversationCache
from agent_core.dispatcher import ToolDispatcher
from agent_core.harness.engine import HarnessEngine
from agent_core.human_gates import HumanGates
from agent_core.leaked_calls import strip_leaked_calls
from agent_core.model_scope import turn_model_scope
from agent_core.notes import automatic_turn_prompt
from agent_core.progress_policy import ProgressPolicy
from agent_core.react_loop import ReActLoop
from agent_core.steering import SteeringInbox, steering_payload
from agent_core.subagent_report import render_for_parent
from agent_core.subagents import SubagentRunner
from agent_core.summarizer import model_summarizer
from agent_core.tool_selection import ToolSelector
from agent_core.tools.registry import ToolRegistry
from agent_core.transcript import repair_tool_pairs
from agent_core.truncation import CUT_REASONS, cut_answer_note
from agent_core.turn_context import (
    OWN_MEMORIES,
    SHARED_MEMORIES,
    after_compaction,
    context_note,
    end_attachments,
)
from agent_core.turn_end import close_unstarted, failed_message, stopped_message
from agent_core.turn_requests import TurnRequests, seed_messages
from agent_core.turn_run import OrchestratorState, SessionStates, TurnRun
from agent_core.turn_stop import TurnStop, TurnStops
from specifications.interfaces.agent import (
    DEFAULT_MAX_TURNS,
    NO_STEP_LIMIT,
    AgentEvent,
    AgentOrchestratorProtocol,
    ApprovalDetails,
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
from specifications.interfaces.compaction import CompactionStoreProtocol
from specifications.interfaces.llm import (
    AttachmentRef,
    ChatMessage,
    ContextWindowExceededError,
    LLMGatewayProtocol,
    ModelCatalogueProtocol,
    ModelExecutionError,
    ModelRouterProtocol,
    current_model_scope,
)
from specifications.interfaces.session import SessionFilesProtocol
from specifications.interfaces.transcript import TranscriptStoreProtocol

logger = logging.getLogger(__name__)

# How long a Stop waits for the database before it stops the turn all the same.
STOP_RECORD_SECONDS = 5.0


@dataclass(frozen=True)
class _AcceptedTurn:
    """What a turn was asked, once its model, its prompt and its tools are settled."""

    user_message: str
    # Written by the platform (a wait that ended, say), not by a person.
    automatic: bool
    react_model: str
    prompt: SystemPrompt | None
    seed_messages: list[ChatMessage]
    whitelisted_tools: list[str] | None
    turn_limit: int
    attachments: list[AttachmentRef]


def _failure_kind(err: Exception) -> dict[str, Any]:
    """What the failed turn's host needs to name it: the platform's own refusal, or that the
    model provider is what failed, so it is not reported as an internal error."""
    if not isinstance(err, ModelExecutionError) or isinstance(err, ContextWindowExceededError):
        return {}
    return {"refusal": err.refusal} if err.refusal else {"error_kind": "provider"}


def _take_partial_reply(ctx: ExecutionContext) -> str:
    if ctx.partial_reply is None:
        return ""
    text, ctx.partial_reply = ctx.partial_reply(), None
    return text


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
        self._session_states: SessionStates = {}
        self._active_tasks: dict[str, asyncio.Task[None]] = {}

        self.dispatcher = ToolDispatcher(registry=registry)
        self.subagent_runner = SubagentRunner(
            gateway=gateway,
            registry=registry,
            configs=subagent_configs,
            dispatcher=self.dispatcher,
            catalogue=catalogue,
        )
        self._registry.bind_subagent_runner(self.subagent_runner)
        self.context_manager = ContextManager(catalogue=catalogue)
        self.conversations = ConversationCache(
            transcript_store,
            compaction_store,
            is_busy=self._active_tasks.__contains__,
            evicted=lambda session_id: self._session_states.pop(session_id, None),
        )
        self.tools = ToolSelector(registry, self.context_manager, self.subagent_runner.roles)
        self.requests = TurnRequests(
            gateway, registry, self.context_manager, self.conversations, self.tools
        )
        self.gates = HumanGates(self._session_states)
        self._progress = ProgressPolicy(self.gates, self._session_states)
        self._steering = SteeringInbox()
        # Set by multi-replica deployments so decisions can reach the replica running the turn.
        self.cluster_relay: ClusterRelayProtocol | None = None
        # Runs the turns of agents whose ``TurnPolicy.harness`` is set (the Claude Code or
        # Codex CLI); ``None``: such turns run the native loop.
        self.harness: HarnessEngine | None = None
        # The stop switch of every turn accepted here, running or not, and the host's durable
        # record of a Stop, written before anything is cancelled.
        self.stops = TurnStops()
        self.record_stop: Callable[[str], Awaitable[None]] | None = None

    @property
    def gateway(self) -> LLMGatewayProtocol:
        """Expose LLM gateway instance for follow-up suggestions and direct model queries."""
        return self._gateway

    @property
    def registry(self) -> ToolRegistry:
        """Expose ToolRegistry instance for dynamic tools and external MCP binding."""
        return self._registry

    def sandbox_tools(self) -> frozenset[str]:
        """The tools an agent without a sandbox does not get."""
        return self._registry.sandbox_tools()

    def get_session_state(self, session_id: str) -> str:
        """Return the current execution state of an agent session."""
        return self._session_states.get(session_id, OrchestratorState.IDLE.value)

    # --- accepting a turn ------------------------------------------------------------------

    def _build_turn_callbacks(
        self,
        session_id: str,
        event_queue: asyncio.Queue[AgentEvent | None],
        parent_model: str,
        external: TurnCallbacks,
    ) -> TurnCallbacks:
        """Collaborators for one turn, closed over this turn's queue and session.

        They travel on the turn's ``ExecutionContext`` rather than being installed on the
        shared registry, so concurrent turns cannot answer each other's approvals.
        ``external`` carries the transport's own collaborators (sandbox provisioning,
        rename, knowledge search, skills).
        """

        def show(event_type: str, payload: dict[str, Any]) -> None:
            event_queue.put_nowait(
                AgentEvent(event_type=event_type, session_id=session_id, payload=payload)
            )

        def _on_diff(diff: FileDiff) -> None:
            show("file_diff", asdict(diff))

        def _on_plan(tasks: list[dict[str, Any]]) -> None:
            show("plan_updated", {"session_id": session_id, "tasks": tasks})

        async def _on_question(
            question: str,
            options: list[str],
            is_multi_select: bool,
            default_rec: str | None,
        ) -> str:
            asked = InteractiveQuestion(
                question_id=f"q_{uuid4().hex[:8]}",
                question_text=question,
                options=options,
                is_multi_select=is_multi_select,
                default_recommended_option=default_rec,
            )
            return await self.gates.answer_to(session_id, event_queue, external.stop, asked)

        async def _ask_person(
            question: str,
            options: list[str],
            is_multi_select: bool,
            default_rec: str | None,
        ) -> tuple[list[str], str | None] | None:
            asked = InteractiveQuestion(
                question_id=f"q_{uuid4().hex[:8]}",
                question_text=question,
                options=options,
                is_multi_select=is_multi_select,
                default_recommended_option=default_rec,
            )
            return await self.gates.reply_to(session_id, event_queue, external.stop, asked)

        async def _on_subagent(role: str, task: str, context: str = "") -> str:
            result = await self.subagent_runner.run(
                request=SubagentTaskRequest(role=role, task=task, context=context),
                session_id=session_id,
                event_queue=event_queue,
                default_model=parent_model or self.default_model,
            )
            return render_for_parent(result)

        async def _on_approval(
            action_type: str,
            description: str,
            risk_level: str,
            details: ApprovalDetails | None = None,
        ) -> str:
            return await self.gates.approval_of(
                session_id,
                event_queue,
                external.stop,
                action_type,
                description,
                risk_level,
                details,
            )

        return replace(
            external,
            diff=_on_diff,
            question=_on_question,
            ask_person=_ask_person,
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
            denied_tools=self.tools.denied_for(denied_tools, policy),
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
        # The ReAct loop (and every synthesis/failure step) runs on the routing table's
        # "react" model; under balanced/economy modes this can differ from the base model.
        react_model = model_router.model_for("react") if model_router else effective_model
        system_prompt, system_prompt_parts = self.tools.defer(
            exec_ctx, whitelisted_tools, system_prompt, system_prompt_parts, react_model
        )
        accepted = _AcceptedTurn(
            user_message=user_message,
            automatic=synthetic_prompt,
            react_model=react_model,
            prompt=system_prompt_parts,
            seed_messages=seed_messages(system_prompt_parts, system_prompt),
            whitelisted_tools=whitelisted_tools,
            turn_limit=max_turns if max_turns is not None else self.max_turns,
            attachments=[] if synthetic_prompt else list(attachments or []),
        )
        task = asyncio.create_task(self._run_react_cycle(accepted, exec_ctx))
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
        conversation = await self.conversations.of(session_id, org_id)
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
            await self.conversations.settle(session_id, org_id, conversation)

    # --- opening a turn --------------------------------------------------------------------

    async def _request(
        self,
        text: str,
        model: str,
        automatic: bool,
        exec_ctx: ExecutionContext,
        attachments: list[AttachmentRef] | None = None,
    ) -> ChatMessage:
        """The message a turn adds to the model's log before anything else. The person's files
        stay on it for the whole turn: a mockup is still there when the last step is written."""
        content = await self.requests.as_read(
            text,
            exec_ctx.session_id,
            model,
            exec_ctx.policy.generation,
            exec_ctx.callbacks.session_files,
        )
        message = (
            automatic_turn_prompt(content)
            if automatic
            else ChatMessage(role="user", content=content)
        )
        number = exec_ctx.turn.index if exec_ctx.turn is not None else None
        return replace(message, turn=number, attachments=attachments or None)

    async def _opened(
        self,
        session_id: str,
        org_id: str,
        conversation: list[ChatMessage],
        exec_ctx: ExecutionContext,
    ) -> bool:
        """Write the turn's opening message, then have the host record that the turn started;
        ``False`` when it must not run (it was stopped meanwhile)."""
        await self.conversations.flush(session_id, org_id, conversation)
        opened = exec_ctx.callbacks.opened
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
        conversation = await self.conversations.of(session_id, org_id)
        content = await self.requests.as_read(
            user_message, session_id, self.default_model, GenerationParams(), session_files
        )
        request = ChatMessage(role="user", content=content, turn=turn.index if turn else None)
        close_unstarted(conversation, request)
        await self.conversations.settle(session_id, org_id, conversation)

    async def _begin_turn_run(self, accepted: _AcceptedTurn, exec_ctx: ExecutionContext) -> TurnRun:
        """Load the conversation and gather what the turn starts with."""
        # Session history holds *conversation only*. The system prompt is composed
        # fresh on every dispatch so its cacheable prefix stays byte-stable while
        # the volatile suffix (thread context, telemetry) may change per turn.
        org_id = exec_ctx.tenant_org_id
        conversation = await self.conversations.of(exec_ctx.session_id, org_id)
        # A previous turn may have been cut off between a tool call and its result.
        conversation[:] = repair_tool_pairs(conversation)
        # Recall happens once at turn start. Memories are written over time, so they belong with
        # the turn's note, never in the cached prefix.
        recall_prompt = accepted.user_message
        if accepted.automatic:
            recall_prompt = latest_person_request(conversation) or recall_prompt
        memories = await self._registry.build_memory_context(recall_prompt)
        shared = exec_ctx.others_spoke
        workspace = await self._registry.build_workspace_context()
        return TurnRun(
            session_id=exec_ctx.session_id,
            org_id=org_id,
            conversation=conversation,
            seed_messages=accepted.seed_messages,
            react_model=accepted.react_model,
            turn_limit=accepted.turn_limit,
            event_queue=exec_ctx.event_queue,
            whitelisted_tools=accepted.whitelisted_tools,
            exec_ctx=exec_ctx,
            context_parts={
                **prompt_parts(accepted.prompt),
                SHARED_MEMORIES if shared else OWN_MEMORIES: (
                    memories if isinstance(memories, str) else ""
                ),
                "workspace_context": workspace if isinstance(workspace, str) else "",
                **attachment_parts(accepted.attachments),
            },
        )

    async def _open_turn(self, run: TurnRun, accepted: _AcceptedTurn) -> bool:
        """Write what opens the turn: the request, then the note of the session's present state.
        ``False`` when the turn must not run."""
        request = await self._request(
            accepted.user_message,
            run.react_model,
            accepted.automatic,
            run.exec_ctx,
            accepted.attachments,
        )
        run.conversation.append(request)
        if not await self._opened(run.session_id, run.org_id, run.conversation, run.exec_ctx):
            return False
        parts = await self.requests.present_state(run)
        if note := context_note(parts, run.conversation, run.number):
            run.conversation.append(note)
        return True

    # --- running it ------------------------------------------------------------------------

    async def _run_react_cycle(self, accepted: _AcceptedTurn, exec_ctx: ExecutionContext) -> None:
        current_execution_ctx.set(exec_ctx)
        run = await self._begin_turn_run(accepted, exec_ctx)
        loop = ReActLoop(
            run,
            registry=self._registry,
            requests=self.requests,
            tools=self.tools,
            dispatcher=self.dispatcher,
            conversations=self.conversations,
            steering=self._steering,
            progress=self._progress,
            states=self._session_states,
        )
        self._steering.open(run.session_id)
        try:
            await self._drive_turn(run, loop, accepted)
        except asyncio.CancelledError:
            if run.is_stopped:
                run.conversation.append(stopped_message(_take_partial_reply(exec_ctx)))
            raise
        except Exception as err:
            await self._fail_turn(run, loop, err)
        finally:
            await self._return_untaken_steering(run)
            end_attachments(run.conversation)
            await self.conversations.settle(run.session_id, run.org_id, run.conversation)

    async def _drive_turn(self, run: TurnRun, loop: ReActLoop, accepted: _AcceptedTurn) -> None:
        """Run ReAct steps until the model answers, the user cancels or the budget ends."""
        if not await self._open_turn(run, accepted):
            return
        await self.requests.emit_status(run, OrchestratorState.RUNNING, "running", "Thinking...")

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
            if await loop.step(step, soft_warn_at):
                return
        await self._synthesize_after_budget(run, loop)

    async def _synthesize_after_budget(self, run: TurnRun, loop: ReActLoop) -> None:
        """The turn budget ran out while tools were still being dispatched: answer anyway."""
        limit = run.turn_limit
        await run.emit(
            "post_failure_synthesis",
            {
                "reason": f"Maximum turn limit reached ({limit} turns). Synthesizing final answer from gathered context.",
                "max_turns": limit,
                "turns_taken": limit,
            },
        )
        await self.requests.emit_status(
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
        text = await self._synthesize_final_answer(run, loop)
        run.conversation.append(ChatMessage(role="assistant", content=text))
        self._session_states[run.session_id] = OrchestratorState.COMPLETED.value
        await self.requests.emit_status(
            run,
            OrchestratorState.COMPLETED,
            "completed",
            "Turn complete (post-turn-budget synthesis).",
        )

    async def _synthesize_final_answer(self, run: TurnRun, loop: ReActLoop) -> str:
        """Force a plain-text final answer, retrying then falling back deterministically.

        Called both when the turn budget is exhausted and after a mid-turn error. An empty
        completion is never reported as success.
        """

        async def _attempt() -> str:
            reply = await loop.engine.within_window(loop.ask_for_final_text)
            text = strip_leaked_calls(reply.text)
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
        observations = _bounded_observation_summary(run.conversation)
        fallback = (
            f"I reached the {run.turn_limit}-step limit before producing a final answer. "
            "Here is what I gathered so far:\n\n" + (observations or "(no tool observations)")
        )
        await run.show_answer_text(fallback)
        return fallback

    async def _fail_turn(self, run: TurnRun, loop: ReActLoop, err: Exception) -> None:
        """Report the failure and, where tool results exist, salvage a partial answer."""
        self._session_states[run.session_id] = OrchestratorState.ERROR.value
        await self.requests.emit_status(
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
            await run.emit(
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
            text = await self._synthesize_final_answer(run, loop)
            run.conversation.append(ChatMessage(role="assistant", content=text))
        except Exception:
            pass

    # --- messages sent meanwhile -----------------------------------------------------------

    def is_running(self, session_id: str) -> bool:
        """Whether a turn of ``session_id`` runs in this process."""
        return self._steering.is_open(session_id) or (
            self.harness is not None and self.harness.is_running(session_id)
        )

    def withdraw_steering(self, session_id: str, message_id: str) -> None:
        """Drop a steering message the turn has not taken yet (the person withdrew it)."""
        if self.harness is not None:
            self.harness.withdraw_steering(session_id, message_id)
        self._steering.withdraw(session_id, message_id)

    def steer(self, session_id: str, message: SteeringMessage) -> bool:
        if self.harness is not None and self.harness.is_running(session_id):
            return self.harness.steer(session_id, message)
        return self._steering.add(session_id, message)

    async def _return_untaken_steering(self, run: TurnRun) -> None:
        """Messages that arrived as the turn ended: the host starts them as the next turn."""
        if untaken := self._steering.close(run.session_id):
            await run.emit("steering_untaken", {"messages": [steering_payload(m) for m in untaken]})

    # --- between turns ---------------------------------------------------------------------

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
        conversation = await self.conversations.of(session_id, org_id)
        # From the log, where secrets are redacted: the checkpoint is stored too.
        conversation = await self.conversations.reread(session_id, org_id, conversation)
        if len(conversation) < 3:
            return None
        effective_model = model or self.default_model
        generation = generation or GenerationParams()
        cleaned = await self.context_manager.enforce_hygiene_async(
            effective_model,
            list(conversation),
            # A manual compaction has no turn, so no tool set to share a cache with.
            summarize=model_summarizer(self._gateway, effective_model),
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
        await self.conversations.record_checkpoint(session_id, org_id, cleaned, conversation)
        # The next turn says again what the compaction removed of the notes.
        conversation.append(after_compaction({}, conversation))
        await self.conversations.flush(session_id, org_id, conversation)
        return cleaned

    async def forget_conversation(self, session_id: str, *, propagate: bool = True) -> None:
        """Drop what this process, and unless this call came from a peer every other one, keeps
        of the conversation: its log was rewritten, so the next turn reads it again."""
        if propagate and self.cluster_relay is not None:
            await self.cluster_relay.broadcast_forget(session_id)
        self.conversations.forget(session_id)
        if self.harness is not None:
            await self.harness.close_session(session_id)

    # --- decisions and Stop ----------------------------------------------------------------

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
