"""The steps of a turn: what the platform's own loop does with each reply of the model.

What it shares with a subagent's loop is in ``step_engine.py``. Its own are the notes that pace a
step, the messages a person sends meanwhile, the write-ahead of tool calls, the turn's cost limit,
and the checks an answer passes before it ends the turn.
"""

from __future__ import annotations

import logging

from agent_core.checklist import (
    merge_verified_answers,
    stale_notice,
    verification_gate_notice,
)
from agent_core.context_parts import take_pending
from agent_core.conversations import ConversationCache
from agent_core.decisions import unasked_decision_notice
from agent_core.dispatcher import ToolDispatcher
from agent_core.leaked_calls import strip_leaked_calls
from agent_core.model_reply import ModelReply
from agent_core.pace import pace_notice
from agent_core.progress_policy import ProgressPolicy, record_toolless_step
from agent_core.steering import SteeringInbox, steering_payload
from agent_core.step_engine import StepEngine
from agent_core.step_status import describe_step
from agent_core.tool_selection import ToolSelector
from agent_core.tools.registry import ToolRegistry
from agent_core.truncation import (
    CONTINUATION_NOTICE,
    CUT_REASONS,
    MAX_CONTINUATIONS,
    MAX_EMPTY_RETRIES,
    TRUNCATED,
    cut_answer_note,
    dangling_preface_notice,
    empty_reply_give_up,
    is_dangling_tool_preface,
    join_parts,
)
from agent_core.turn_context import added_note, image_note, lasting
from agent_core.turn_end import (
    ANSWER_KEPT,
    COST_LIMIT_STATUS,
    cost_limit_message,
    is_finished_answer,
)
from agent_core.turn_requests import TurnRequests
from agent_core.turn_run import OrchestratorState, SessionStates, TurnRun
from specifications.interfaces.agent import NO_STEP_LIMIT
from specifications.interfaces.llm import ChatMessage

logger = logging.getLogger(__name__)


def _assistant(content: str, reply: ModelReply) -> ChatMessage:
    return ChatMessage(
        role="assistant",
        content=content,
        reasoning=reply.reasoning or None,
        reasoning_blocks=reply.reasoning_blocks or None,
    )


class ReActLoop:
    """The steps of one turn (a ``StepLoop``)."""

    def __init__(
        self,
        run: TurnRun,
        *,
        registry: ToolRegistry,
        requests: TurnRequests,
        tools: ToolSelector,
        dispatcher: ToolDispatcher,
        conversations: ConversationCache,
        steering: SteeringInbox,
        progress: ProgressPolicy,
        states: SessionStates,
    ) -> None:
        self._run = run
        self._registry = registry
        self._requests = requests
        self._tools = tools
        self._dispatcher = dispatcher
        self._conversations = conversations
        self._steering = steering
        self._progress = progress
        self._states = states
        self.engine = StepEngine(self)

    async def step(self, step: int, soft_warn_at: int) -> bool:
        """One model call and the tools it asked for; True once the turn is complete."""
        run = self._run
        run.step = step
        await self._take_steering()
        self._pace(soft_warn_at)
        reply = await self.engine.reply()
        if (limit := self._reached_cost_limit(reply)) is not None:
            return await self._end_at_cost_limit(reply, limit)
        return await self.engine.act_on(reply)

    async def _take_steering(self) -> None:
        """Add what the person sent during the turn to the conversation, before the next step."""
        run, ctx = self._run, self._run.exec_ctx
        if poll := ctx.callbacks.poll_steering if ctx.callbacks else None:
            await poll()
        taken = self._steering.take(run.session_id)
        for message in taken:
            ctx.message_taken()
            if message.author_user_id not in (None, ctx.tenant_user_id):
                ctx.others_spoke = True
            content = await self._requests.as_read(
                message.content,
                run.session_id,
                run.react_model,
                ctx.policy.generation,
                ctx.callbacks.session_files,
            )
            run.conversation.append(
                ChatMessage(
                    role="user",
                    content=content,
                    author_user_id=message.author_user_id,
                    name="user_steering",
                    turn=run.number,
                )
            )
            await run.emit("user_steer", steering_payload(message))
        if taken:
            await self._flush()

    def _pace(self, soft_warn_at: int) -> None:
        run, ctx = self._run, self._run.exec_ctx
        if run.step == soft_warn_at:
            run.stand(
                f"Budget notice: {run.turn_limit - run.step} of {run.turn_limit} reasoning "
                "steps remain. Begin converging now - stop opening new lines of "
                "investigation and be ready to deliver a complete final answer."
            )
        if reminder := stale_notice(run.conversation):
            run.next_notes.append(reminder)
        may_edit = not ctx.plan_mode and bool(ctx.active_repository)
        if pace := pace_notice(run.conversation, may_edit=may_edit):
            run.next_notes.append(pace)

    async def _flush(self) -> None:
        run = self._run
        await self._conversations.flush(run.session_id, run.org_id, run.conversation)

    async def _end_with(self, answer: str, status: str = "Turn complete.", **extra: str) -> None:
        self._states[self._run.session_id] = OrchestratorState.COMPLETED.value
        await self._run.emit("answer", {"content": answer})
        await self._requests.emit_status(
            self._run, OrchestratorState.COMPLETED, "completed", status, **extra
        )

    # --- what the step engine asks of the loop ----------------------------------------------

    @property
    def model(self) -> str:
        return self._run.react_model

    @property
    def label(self) -> str:
        return self._run.session_id

    async def ask(self, *, force_compaction: bool) -> ModelReply:
        reply = await self._requests.ask(self._run, force_compaction=force_compaction)
        if reply.asked_with is not None:
            self._run.conversation.append(reply.asked_with)
        return reply

    async def ask_for_final_text(self, *, force_compaction: bool) -> ModelReply:
        """Ask on the turn's own tools, so the cached prefix holds, but let it call none: a
        tool-happy model would answer with yet another call."""
        return await self._requests.ask(
            self._run, force_compaction=force_compaction, tool_choice="none"
        )

    def estimated_tokens(self) -> int:
        return self._requests.estimated_tokens(self._run)

    def window_refused(self, refused_at: int, observed_window: int) -> None:
        self._run.refused_at, self._run.observed_window = refused_at, observed_window

    def tell(self, notice: str) -> None:
        self._run.next_notes.append(notice)

    def steps_left(self) -> int | None:
        run = self._run
        return None if run.turn_limit == NO_STEP_LIMIT else max(0, run.turn_limit - run.step - 1)

    def answer_stands(self) -> bool:
        return False

    def why_empty(self, finish_reason: str | None) -> str:
        if self._run.answer_parts:
            return cut_answer_note(TRUNCATED).strip()
        return empty_reply_give_up(finish_reason, answered=bool(self._run.draft_answer))

    async def give_up(self, said: str, explanation: str) -> bool:
        """End the turn on the platform's account of why it stops, after what was answered."""
        run = self._run
        # What the person was already given: the parts of a cut answer, or the one before a check.
        answered = join_parts(run.answer_parts, said)
        if run.draft_answer:
            answered = merge_verified_answers(run.draft_answer, answered)
        answer = f"{answered}\n\n{explanation}".strip()
        await run.show_answer_text(explanation)
        # The conversation already holds the earlier parts.
        content = f"{said}\n\n{explanation}".strip()
        run.conversation.append(ChatMessage(role="assistant", content=content))
        await self._end_with(answer)
        return True

    # --- tool calls ------------------------------------------------------------------------

    async def run_calls(self, reply: ModelReply) -> bool:
        run = self._run
        await self._requests.emit_status(
            run, OrchestratorState.RUNNING, "running", describe_step(reply.tool_calls)
        )
        await self._dispatcher.execute_tool_calls(
            run.session_id,
            reply.tool_calls,
            run.event_queue,
            run.conversation,
            text=reply.text,
            reasoning=reply.reasoning,
            reasoning_blocks=reply.reasoning_blocks,
            record=self._write_ahead,
        )
        return await self._after_tool_calls(reply)

    async def _write_ahead(self, result: ChatMessage | None) -> None:
        run = self._run
        async with run.writing:  # parallel calls end together, and the log numbers its messages
            await self._conversations.write_ahead(
                run.session_id, run.org_id, run.conversation, result
            )

    async def _after_tool_calls(self, reply: ModelReply) -> bool:
        """Record a step's tool results; True when a ``wait_for`` ended the turn."""
        run = self._run
        await self._progress.after_calls(run, reply.tool_calls)
        self._show_step_results()
        await self._flush()
        # Only a wait that will wake the session ends the turn (and the mark is reset).
        registered, run.exec_ctx.wait_registered = run.exec_ctx.wait_registered, False
        if registered:
            self._states[run.session_id] = OrchestratorState.WAITING.value
            await self._requests.emit_status(
                run,
                OrchestratorState.WAITING,
                "waiting",
                "Turn entered waiting state for external condition.",
            )
        return registered

    def _show_step_results(self) -> None:
        """Add what the step's tools put before the model beside their results: the instructions
        they brought into effect (MCP guidance, a cloned repository's), the images they opened."""
        run, ctx = self._run, self._run.exec_ctx
        parts = take_pending(ctx)
        run.context_parts.update(lasting(parts))
        if note := added_note(parts, run.conversation, run.number):
            run.conversation.append(note)
        if ctx.turn_images:
            run.conversation.append(image_note(ctx.turn_images, run.number))
            ctx.turn_images.clear()

    # --- the turn's cost limit -------------------------------------------------------------

    def _reached_cost_limit(self, reply: ModelReply) -> float | None:
        """Count the step's cost; the limit, once the turn's spend is there."""
        run, spend = self._run, self._run.exec_ctx.turn_spend
        # Subagents spend during the parent's tool calls: their cost counts against the
        # turn's cap like the parent's own steps.
        spend.parent_usd += reply.cost_usd
        run.cumulative_cost_usd += reply.cost_usd + spend.take_unreported()
        limit = run.exec_ctx.policy.max_turn_cost_usd
        if limit is None or run.cumulative_cost_usd < limit:
            return None
        logger.warning(
            "Turn cost limit ($%.2f) reached in %s; stopping at step boundary",
            limit,
            run.session_id,
        )
        return limit

    async def _end_at_cost_limit(self, reply: ModelReply, limit: float) -> bool:
        """End the turn at its cost limit: with its answer when it has just given one, else saying
        what stopped it and what was left undone."""
        run = self._run
        said = strip_leaked_calls(reply.text)
        finished = is_finished_answer(said, reply.tool_calls)
        if run.draft_answer:
            said = merge_verified_answers(run.draft_answer, said) if said else run.draft_answer
            run.draft_answer = None
        if finished:
            run.conversation.append(_assistant(said, reply))
            await self._end_with(said)
            return True
        content = cost_limit_message(limit, run.cumulative_cost_usd, said, reply.tool_calls)
        await run.show_answer_text(content.removeprefix(said.strip()))
        run.conversation.append(ChatMessage(role="assistant", content=content))
        await self._end_with(
            content, f"Turn cost limit (${limit:.2f}) reached.", outcome=COST_LIMIT_STATUS
        )
        return True

    # --- answers ---------------------------------------------------------------------------

    async def take_answer(self, reply: ModelReply) -> bool:
        """Handle a model step that returned text without tool calls; True once the turn ends."""
        run, retries = self._run, self.engine.retries
        cut = reply.finish_reason in CUT_REASONS
        if cut and run.continuations < MAX_CONTINUATIONS and not run.on_last_step():
            await self._continue_cut_answer(reply)
            return False
        if (
            not run.on_last_step()
            and is_dangling_tool_preface(reply.text)
            and retries.empty < MAX_EMPTY_RETRIES
        ):
            retries.empty += 1
            await self._ask_for_announced_call()
            return False
        retries.empty = 0
        part = reply.text + cut_answer_note(reply.finish_reason) if cut else reply.text
        answer = join_parts(run.answer_parts, part)
        run.answer_parts, run.continuations = [], 0
        if run.draft_answer:
            answer = merge_verified_answers(run.draft_answer, answer)
            run.draft_answer = None
        run.conversation.append(_assistant(part, reply))
        if await self._reopen_for_unasked_decision(answer) or await self._reopen_to_verify(answer):
            record_toolless_step(run)
            await self._flush()
            return False
        await self._end_with(answer)
        return True

    async def _continue_cut_answer(self, reply: ModelReply) -> None:
        """Keep the part of an answer that arrived, and ask for the rest."""
        run = self._run
        run.continuations += 1
        run.answer_parts.append(reply.text)
        run.conversation.append(_assistant(reply.text, reply))
        run.next_notes.append(CONTINUATION_NOTICE)
        await run.emit(ANSWER_KEPT, {})
        await self._flush()

    async def _ask_for_announced_call(self) -> None:
        run = self._run
        logger.warning(
            "Model %s stopped after a tool preface in %s (retry %d)",
            run.react_model,
            run.session_id,
            self.engine.retries.empty,
        )
        await self._requests.emit_status(
            run, OrchestratorState.RUNNING, "running", "Continuing...", discard_partial=True
        )
        run.next_notes.append(dangling_preface_notice())
        record_toolless_step(run)

    async def _reopen_for_unasked_decision(self, answer: str) -> bool:
        """Send an answer that ends on an open choice back once, to ask it with ``ask_question``.

        Only when someone can answer this turn's questions and the agent may ask them; never on
        the last step, where the answer must stand.
        """
        run = self._run
        if run.decision_reminded or run.on_last_step():
            return False
        if self._registry._turn_callback("question") is None:
            return False
        if not any(t.name == "ask_question" for t in self._tools.allowed(run.whitelisted_tools)):
            return False
        reminder = unasked_decision_notice(answer)
        if reminder is None:
            return False
        run.decision_reminded = True
        run.draft_answer = answer
        await run.emit(ANSWER_KEPT, {})
        run.next_notes.append(reminder)
        return True

    async def _reopen_to_verify(self, answer: str) -> bool:
        """Send the first answer after unchecked changes back once, to verify them.

        Never on the final step, so the substantive answer is never lost to budget exhaustion.
        Unfinished checklist items do not block turn completion across turns (checklists are
        scratchpads, not blockers).
        """
        run = self._run
        if (
            run.verification_reminded
            or run.on_last_step()
            # Without a sandbox there is nothing to run.
            or not run.exec_ctx.policy.sandbox_enabled
        ):
            return False
        reminder = verification_gate_notice(run.conversation)
        if not reminder:
            return False
        run.verification_reminded = True
        run.draft_answer = answer
        await run.emit(ANSWER_KEPT, {})
        run.next_notes.append(reminder)
        return True
