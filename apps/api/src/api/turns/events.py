"""Turning the orchestrator's events into published session events, one small handler each."""

from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Any

from agent_core.argument_redaction import redact_arguments, redact_value
from agent_core.decisions import GATE_SETTLED
from agent_core.permissions import rememberable_command
from agent_core.subagent_events import CHILD_TOOL_COMPLETED, CHILD_TOOL_STARTED
from agent_core.tools.git_tools import (
    PUBLISHED_WITHOUT_PULL_REQUEST,
    PULL_REQUEST_CREATED,
    parse_pull_request_url,
)
from agent_core.turn_end import ANSWER_KEPT, COST_LIMIT_STATUS

from api.services import outbound_webhooks
from api.services.approval_rules import REPOSITORY, allowed_scopes, offered_options
from api.services.github_watches import GithubWatchStore
from api.services.metrics import record_tool_call
from api.services.mission_records import RUN_ID_KEY, note_pull_request
from api.services.pull_request_results import record_opened
from api.services.queued_messages import QueuedMessageStore
from api.services.session_support import _new_message_id
from api.services.turn_trace import record_running_tool_call, user_turn_index
from api.turns.attention import update_attention
from api.turns.context import TurnContext, approver_of, sole_member
from api.turns.continuation import start_task
from api.turns.gates import _forget_pending_decisions, _remember_pending_decision
from api.turns.held_stream import HeldStream
from api.turns.model_usage import record_model_call
from api.turns.needs_input import announce_request, announce_settled
from api.turns.subagent_callbacks import child_step
from specifications.interfaces.agent import PLAN_APPROVAL_ACTION, AgentEvent, RunningTurnLive
from specifications.interfaces.events import EventType, SessionEvent
from specifications.interfaces.llm import ChatMessage
from specifications.interfaces.session import SessionRecord
from specifications.interfaces.turn_marks import drop_gate, keep_gate

logger = logging.getLogger(__name__)

Handler = Callable[[AgentEvent], Awaitable[None]]


def _command_of(approval: dict[str, Any]) -> str | None:
    arguments = approval.get("arguments")
    return rememberable_command(
        str(approval.get("tool") or ""), arguments if isinstance(arguments, dict) else {}
    )


def _parse_arguments(raw: Any) -> Any:
    """Tool arguments arrive as a JSON string; a malformed one becomes an empty object."""
    if not isinstance(raw, str):
        return raw
    try:
        return json.loads(raw)
    except Exception:
        return {}


# Events that say the model's own text is over, so what was held of it can go. Anything else
# (a background child's step, say) can arrive between two chunks of one secret.
_ENDS_TEXT = frozenset(
    {
        "tool_call",
        "approval_required",
        "interactive_question",
        "status",
        "answer",
        "model_usage",
        "context_compacted",
        "post_failure_synthesis",
        "user_steer",
    }
)

# Tools whose success means commits left the sandbox: each publication is audited on its own.
PUBLISHING_TOOLS = frozenset({"git_push", "git_open_pr"})


async def _pull_request_opened(ctx: TurnContext, pull: tuple[str, int], result: str) -> None:
    """Report the pull request to the organization's webhooks, and to the mission run it
    belongs to (its ``pull_request`` delivery checks it was opened)."""
    url = result.split(": ", 1)[-1].split()[0]
    await outbound_webhooks.emit(
        ctx.req.db_mgr,
        ctx.session.tenant_org_id,
        "pr.opened",
        {"session_id": ctx.session_id, "repository": pull[0], "number": pull[1], "url": url},
    )
    metadata = ctx.session.metadata
    if result.startswith(PULL_REQUEST_CREATED):
        by = ctx.binding.policy.attribution
        await record_opened(
            ctx.req.db_mgr, ctx.session.tenant_org_id, ctx.session_id, metadata, pull, url,
            agent_id=by.agent_id, team_id=by.team_id,
        )  # fmt: skip
    if isinstance(metadata, dict) and metadata.get(RUN_ID_KEY):
        await ctx.req.store.mutate_session(
            ctx.session_id, ctx.session.tenant_org_id, note_pull_request(url)
        )


def published_result(result: object) -> bool:
    """Whether a publishing tool's result says a branch or pull request left the sandbox."""
    text = str(result or "")
    return text.startswith(
        ("Published ", "Pushed ", "Pull request opened", PUBLISHED_WITHOUT_PULL_REQUEST)
    )


class TokenCoalescer:
    """Buffers streaming token deltas to reduce event volume and bus write amplification.

    Flushes to the event bus when:
    1. Buffered character count reaches ``max_chars`` (~400 chars).
    2. Elapsed time since first buffered token reaches ``max_delay_ms`` (~100 ms).
    3. The token stream shifts between assistant text and reasoning thoughts.
    4. Any non-token event arrives (preserving causal ordering).
    5. The turn ends.
    """

    def __init__(
        self,
        publish_fn: Callable[[EventType, dict[str, Any]], Awaitable[None]],
        max_chars: int = 400,
        max_delay_ms: float = 100.0,
    ) -> None:
        self._publish_fn = publish_fn
        self._max_chars = max_chars
        self._max_delay_seconds = max_delay_ms / 1000.0
        self._current_type: EventType | None = None
        self._buffer: list[str] = []
        self._first_buffered_at: float = 0.0
        self._char_count: int = 0
        self._timer_task: asyncio.Task[None] | None = None
        # The timer flushes from its own task while the turn keeps adding: one flush at a time,
        # so chunks are published in the order they were streamed.
        self._flushing = asyncio.Lock()

    async def add(self, event_type: EventType, delta: str) -> None:
        if not delta:
            return
        now = time.monotonic()
        if self._current_type is not None and self._current_type != event_type:
            await self.flush()
        if self._current_type is None:
            self._current_type = event_type
            self._first_buffered_at = now
            self._schedule_timer()
        self._buffer.append(delta)
        self._char_count += len(delta)
        if (
            self._char_count >= self._max_chars
            or (now - self._first_buffered_at) >= self._max_delay_seconds
        ):
            await self.flush()

    def _schedule_timer(self) -> None:
        self._cancel_timer()
        self._timer_task = asyncio.create_task(self._timer_flush())

    def _cancel_timer(self) -> None:
        # Never the task doing the flush: the timer cancelling itself aborted the publish after
        # the buffer was taken, and the chunk was lost (thoughts streamed with words missing).
        if self._timer_task is not None and self._timer_task is not asyncio.current_task():
            self._timer_task.cancel()
        self._timer_task = None

    async def _timer_flush(self) -> None:
        try:
            await asyncio.sleep(self._max_delay_seconds)
        except asyncio.CancelledError:
            return
        await self.flush()

    @asynccontextmanager
    async def held(self) -> AsyncIterator[None]:
        """No chunk is being published while inside: what was published so far is settled."""
        async with self._flushing:
            yield

    async def flush(self) -> None:
        self._cancel_timer()
        async with self._flushing:
            if self._current_type is None or not self._buffer:
                self._current_type = None
                self._buffer.clear()
                self._char_count = 0
                return
            merged_delta = "".join(self._buffer)
            event_type = self._current_type
            self._current_type = None
            self._buffer.clear()
            self._char_count = 0
            await self._publish_fn(event_type, {"delta": merged_delta})


class TurnEventHandlers:
    """Dispatch table: one method per orchestrator event type."""

    def __init__(self, ctx: TurnContext) -> None:
        self.ctx = ctx
        self._coalescer = TokenCoalescer(self._publish_streamed)
        # Streamed text passes through these, so nothing kept or published holds a secret.
        self._streams = {
            kind: HeldStream(ctx.redactor) for kind in (EventType.TOKEN, EventType.REASONING_TOKEN)
        }
        # Characters streamed into the turn's text and reasoning that no published event holds
        # yet; changed only inside the coalescer's publish lock, so a snapshot taken there is exact.
        self._unpublished: dict[EventType, int] = {EventType.TOKEN: 0, EventType.REASONING_TOKEN: 0}
        self._question_timers: set[asyncio.Task[None]] = set()
        self._intervening_tool_called = False
        self._step_text_parts: list[str] = []
        # How many of the turn's ``assistant_parts`` a retry must leave (``ANSWER_KEPT``).
        self._kept_parts = 0
        self._tool_prefaces: list[str] = []
        self._step_prefaces: dict[str, str] = {}
        # The reasoning that led to a call, by call id, until the call completes.
        self._step_reasoning: dict[str, str] = {}
        # Calls whose output already reached the terminal while they ran.
        self._streamed_calls: set[str] = set()
        # What the session is marked as waiting on (see ``turns/attention.py``), and the gates
        # that wait on a person, by question or approval id: several can be open at once.
        self._awaiting: str | None = None
        self._open_gates: dict[str, str] = {}
        self._handlers: dict[str, Handler] = {
            "model_usage": self._model_usage,
            "thought": self._thought,
            "tool_call": self._tool_call,
            "tool_completed": self._tool_completed,
            "file_diff": self._file_diff,
            "instructions_cut": self._instructions_cut,
            "checkpoint_failed": self._checkpoint_failed,
            "command_output": self._command_output,
            "interactive_question": self._interactive_question,
            GATE_SETTLED: self._gate_settled,
            "approval_required": self._approval_required,
            "plan_updated": self._plan_updated,
            "status": self._status,
            "answer": self._answer,
            ANSWER_KEPT: self._answer_kept,
            "subagent_started": self._forward(EventType.SUBAGENT_STARTED),
            "subagent_progress": self._forward(EventType.SUBAGENT_PROGRESS),
            "subagent_completed": self._forward(EventType.SUBAGENT_COMPLETED),
            CHILD_TOOL_STARTED: self._child_step,
            CHILD_TOOL_COMPLETED: self._child_step,
            "context_compacted": self._context_compacted,
            "post_failure_synthesis": self._post_failure_synthesis,
            "user_steer": self._user_steer,
            "harness_quota": self._harness_status("quota"),
            "harness_context": self._harness_status("context"),
            "steering_untaken": self._steering_untaken,
        }

    async def handle(self, event: AgentEvent) -> None:
        if event.event_type in _ENDS_TEXT and event.payload.get("role") != "subagent":
            await self._release_streams()
        if event.event_type != "thought":
            await self._coalescer.flush()
        handler = self._handlers.get(event.event_type)
        if handler is not None:
            await handler(event)

    async def _mark_awaiting(self, kind: str | None) -> None:
        """Tell the sidebar the session waits on a person (or no longer does)."""
        if self._awaiting == kind:
            return
        self._awaiting = kind
        ctx = self.ctx
        await update_attention(
            ctx.req.store,
            ctx.req.event_bus,
            ctx.session_id,
            ctx.session.tenant_org_id,
            awaiting_input=kind,
            clear_awaiting=kind is None,
        )

    async def _keep_gate(self, gate_id: str, kind: str, payload: dict[str, Any]) -> None:
        """On the record before it is published: a server that starts showing the session
        elsewhere (a Slack thread) finds it there, or hears its event."""
        if gate_id:
            await self.ctx.req.store.mutate_session(
                self.ctx.session_id,
                self.ctx.session.tenant_org_id,
                lambda record: keep_gate(record, gate_id, kind, payload),
            )

    async def _open_gate(self, gate_id: str, kind: str, payload: dict[str, Any]) -> None:
        self._open_gates[gate_id] = kind
        await self._mark_awaiting(kind)
        await announce_request(self.ctx, gate_id, kind, payload)

    async def _gate_settled(self, event: AgentEvent) -> None:
        gate_id = str(event.payload.get("gate_id") or "")
        state = self.ctx.state
        # A gate given up on keeps its question: a restart shows it to the person again.
        if event.payload.get("answered") and state.open_decision is not None:
            if state.open_decision.get("question_id") == gate_id:
                state.open_decision = None
        kind = self._open_gates.pop(gate_id, None)
        if kind is not None:
            await announce_settled(self.ctx, gate_id, kind, event.payload)
            await self.ctx.req.store.mutate_session(
                self.ctx.session_id,
                self.ctx.session.tenant_org_id,
                lambda record: drop_gate(record, gate_id),
            )
            if kind == "approval":
                # Whoever answered, wherever: every other place that shows the request drops it.
                decided: dict[str, Any] = {"action_id": gate_id}
                if event.payload.get("answered"):
                    decided["approved"] = bool(event.payload.get("approved"))
                await self._publish(EventType.APPROVAL_DECIDED, decided)
            await self._mark_awaiting(next(reversed(self._open_gates.values()), None))

    def _take_step_reasoning(self, call_id: str) -> None:
        """Keep the reasoning since the last call with this one (the first call of its step).

        Saved with the call, a reloaded session shows each thought between the steps it led
        to, as they streamed, instead of one block before every call of the turn.
        """
        state = self.ctx.state
        reasoning = "".join(state.reasoning_parts[state.reasoning_attached :]).strip()
        state.reasoning_attached = len(state.reasoning_parts)
        if reasoning and call_id:
            self._step_reasoning[call_id] = reasoning

    def _commit_step_text(self) -> None:
        if self._step_text_parts:
            text = "".join(self._step_text_parts)
            if text.strip():
                state = self.ctx.state
                if state.assistant_parts:
                    last = state.assistant_parts[-1]
                    separator = "\n" if last.endswith("\n") else "\n\n"
                    state.assistant_parts.append(separator)
                state.assistant_parts.append(text)
            self._step_text_parts.clear()

    async def flush(self) -> None:
        await self._release_streams()
        await self._coalescer.flush()
        self._commit_step_text()

    def close(self) -> None:
        """The turn is over: a question it asked can no longer time out."""
        for timer in self._question_timers:
            timer.cancel()

    # -- helpers ------------------------------------------------------------------------

    async def _stream(self, event_type: EventType, text: str) -> None:
        if not text:
            return
        if event_type is EventType.REASONING_TOKEN:
            self.ctx.state.reasoning_parts.append(text)
        else:
            self._step_text_parts.append(text)
        self._unpublished[event_type] += len(text)
        await self._coalescer.add(event_type, text)

    async def _release_streams(self) -> None:
        for event_type, stream in self._streams.items():
            await self._stream(event_type, stream.release())

    def _scrubbed(self, value: Any) -> Any:
        """``value`` with the secrets the model may have written out taken from its strings."""
        redactor = self.ctx.redactor
        return redactor.scrub_value(value) if redactor else value

    async def _publish(self, event_type: EventType, payload: dict[str, Any]) -> None:
        await self.ctx.req.event_bus.publish(
            SessionEvent(session_id=self.ctx.session_id, event_type=event_type, payload=payload)
        )

    def _forward(self, event_type: EventType) -> Handler:
        async def forward(event: AgentEvent) -> None:
            await self._publish(event_type, self._scrubbed(event.payload))

        return forward

    # -- handlers -----------------------------------------------------------------------

    async def _child_step(self, event: AgentEvent) -> None:
        """A subagent's own step: shown nested under the delegation, never one of the turn's."""
        if (mapped := child_step(event)) is not None:
            await self._publish(mapped[0], self._scrubbed(mapped[1]))

    async def _context_compacted(self, event: AgentEvent) -> None:
        self.ctx.trace.record_compaction(event.payload)
        await self._publish(EventType.CONTEXT_COMPACTED, event.payload)

    async def _model_usage(self, event: AgentEvent) -> None:
        # Per-turn token telemetry for cost attribution. Internal only: it is
        # recorded on the trace, never republished to the event bus.
        await record_model_call(self.ctx, event.payload)

    async def _thought(self, event: AgentEvent) -> None:
        state = self.ctx.state
        delta = str(event.payload.get("delta") or "")
        event_type, other = EventType.TOKEN, EventType.REASONING_TOKEN
        if event.payload.get("is_reasoning", False):
            event_type, other = other, event_type
        elif state.first_token_at is None and delta:
            state.first_token_at = time.monotonic()
        # The other text is over: what it held comes first.
        await self._stream(other, self._streams[other].release())
        await self._stream(event_type, self._streams[event_type].add(delta))
        await asyncio.sleep(0)

    def _take_step_preface(self, call_id: str) -> str:
        """Extract text emitted before a tool call, committing any leading multi-paragraph answer."""
        if not self._step_text_parts:
            return ""
        raw = "".join(self._step_text_parts)
        self._step_text_parts.clear()
        if "\n\n" in raw.strip() and len(raw.strip()) >= 500:
            body, _, tail = raw.strip().rpartition("\n\n")
            if body.strip() and len(tail.strip()) <= 200 and tail.strip().endswith(":"):
                self._step_text_parts.append(body.strip())
                self._commit_step_text()
                raw = tail.strip()
        self._tool_prefaces.append(raw)
        if call_id:
            self._step_prefaces[call_id] = raw
        return raw

    def _safe_arguments(self, event: AgentEvent) -> Any:
        redactor = self.ctx.redactor
        return redact_arguments(
            event.payload.get("arguments", "{}"), redactor.redact_text if redactor else None
        )

    async def _tool_call(self, event: AgentEvent) -> None:
        self._intervening_tool_called = True
        call_id = str(event.payload.get("id") or "")
        preface = self._take_step_preface(call_id)
        raw_args = self._safe_arguments(event)
        arguments = _parse_arguments(raw_args)
        tool_name = event.payload.get("name", "")
        now_epoch = int(time.time())
        self._take_step_reasoning(call_id)
        start_payload: dict[str, Any] = {
            "id": event.payload.get("id"),
            "name": tool_name,
            "arguments": arguments,
            "created_at": now_epoch,
        }
        if preface:
            start_payload["preface"] = preface
        await self._publish(EventType.TOOL_STARTED, start_payload)
        # Stream status updates for telemetry HUD
        if tool_name == "bash_exec":
            command = arguments.get("command", "")
            await self._publish(
                EventType.LOG_CHUNK,
                {
                    "text": f"\r\n\x1b[38;5;208m$ {command}\x1b[0m\r\n",
                    "tool_call_id": str(event.payload.get("id") or ""),
                },
            )

    async def _tool_completed(self, event: AgentEvent) -> None:
        ctx = self.ctx
        # The dispatcher redacted them; a harness's events arrive as its process wrote them.
        arguments = _parse_arguments(self._safe_arguments(event))
        tool_name = event.payload.get("name", "")
        result_output = event.payload.get("result", "")
        # Redaction: scrub tool output before it lands in the trace, the
        # persisted history or the terminal log. Only the marker and the count survive,
        # never the value that was removed.
        redaction = ctx.redactor.redact(result_output) if isinstance(result_output, str) else None
        if redaction is not None:
            result_output = redaction.text
        tool_data: dict[str, Any] = {
            "id": event.payload.get("id"),
            "name": tool_name,
            "arguments": arguments,
            "result": result_output,
            "status": event.payload.get("status", "completed"),
            "duration_ms": event.payload.get("duration_ms", 0),
            "created_at": int(time.time()),
        }
        if cwd := event.payload.get("cwd"):
            tool_data["cwd"] = str(cwd)
        total_redacted = (redaction.count if redaction is not None else 0) + int(
            event.payload.get("redacted") or 0
        )
        if total_redacted:
            # The "redaction applied" marker lives on the stored trace/event so a reader knows
            # the result was scrubbed, not that the tool returned this.
            tool_data["redacted"] = total_redacted
        # Tool metric recorded at the app layer, not in the registry, so the agent-core
        # package never imports the application (layering invariant).
        record_tool_call(tool_name, tool_data.get("duration_ms", 0) / 1000.0 or None)
        await ctx.audit.record_tool_call(
            org_id=ctx.session.tenant_org_id,
            actor_user_id=ctx.session.tenant_user_id,
            session_id=ctx.session_id,
            tool_name=tool_name,
            status=str(tool_data.get("status") or "completed"),
            duration_ms=int(tool_data.get("duration_ms") or 0),
            redacted=bool(total_redacted > 0),
            redaction_count=total_redacted,
        )
        if tool_name in PUBLISHING_TOOLS and published_result(result_output):
            await ctx.audit.record_git_publish(
                org_id=ctx.session.tenant_org_id,
                actor_user_id=ctx.session.tenant_user_id,
                session_id=ctx.session_id,
                tool_name=tool_name,
                outcome=str(result_output).splitlines()[0],
            )
            if tool_name == "git_open_pr" and (pull := parse_pull_request_url(str(result_output))):
                await _pull_request_opened(ctx, pull, str(result_output))
        await self._publish(EventType.TOOL_COMPLETED, tool_data)
        call_id_str = str(tool_data.get("id") or "")
        if reasoning := self._step_reasoning.pop(call_id_str, ""):
            tool_data["reasoning"] = reasoning
        if preface := self._step_prefaces.pop(call_id_str, ""):
            tool_data["preface"] = preface
        tool_data["seq"] = ctx.req.event_bus.latest_seq(ctx.session_id)
        ctx.state.executed_tools.append(tool_data)
        ctx.trace.record_tool_call(tool_data)
        await record_running_tool_call(
            ctx.req.db_mgr, ctx.trace.trace_id, ctx.session.tenant_org_id, tool_data
        )
        # A call that streamed its output has already shown it; the result only closes the block.
        call_id = str(tool_data.get("id") or "")
        if call_id in self._streamed_calls:
            self._streamed_calls.discard(call_id)
            await self._publish(EventType.LOG_CHUNK, {"text": "\r\n", "tool_call_id": call_id})
        elif tool_name == "bash_exec" and result_output:
            text = result_output if isinstance(result_output, str) else str(result_output)
            await self._publish(
                EventType.LOG_CHUNK, {"text": f"{text}\r\n", "tool_call_id": call_id}
            )

    async def _command_output(self, event: AgentEvent) -> None:
        """Output a running command printed so far (already redacted by the dispatcher)."""
        call_id = str(event.payload.get("tool_call_id") or "")
        self._streamed_calls.add(call_id)
        await self._publish(
            EventType.LOG_CHUNK,
            {"text": str(event.payload.get("text") or ""), "tool_call_id": call_id},
        )

    async def _file_diff(self, event: AgentEvent) -> None:
        # A diff's context lines show what the file holds, secrets the model never saw included.
        payload = self._scrubbed(event.payload)
        self.ctx.trace.record_file_diff(payload)
        await self._publish(EventType.FILE_DIFF, payload)

    async def _checkpoint_failed(self, event: AgentEvent) -> None:
        await self._publish(EventType.CHECKPOINT_FAILED, event.payload)

    async def _instructions_cut(self, event: AgentEvent) -> None:
        await self._publish(EventType.INSTRUCTIONS_CUT, event.payload)

    async def _interactive_question(self, event: AgentEvent) -> None:
        ctx = self.ctx
        question = self._scrubbed(event.payload)
        ctx.state.open_decision = dict(question)
        if ctx.req.db_mgr is not None:
            await _remember_pending_decision(ctx.req.db_mgr, ctx.trace, ctx.state.open_decision)
        # Not kept with the stored copy: once the turn is gone, whoever answers starts their own.
        sole = sole_member(ctx)
        shown = {**question, **({"answerer_user_id": sole} if sole else {})}
        await self._keep_gate(str(question.get("question_id") or ""), "question", shown)
        await self._publish(EventType.DECISION_REQUIRED, shown)
        await self._open_gate(str(question.get("question_id") or ""), "question", shown)
        timeout = ctx.governance.question_timeout_seconds
        if timeout and event.payload.get("question_id"):
            timer = asyncio.create_task(
                self._close_unanswered_question(question, after_seconds=timeout)
            )
            self._question_timers.add(timer)
            timer.add_done_callback(self._question_timers.discard)

    async def _close_unanswered_question(
        self, question: dict[str, Any], *, after_seconds: int
    ) -> None:
        """Answer a question nobody answered in time, along the path a person's answer takes,
        so the turn resumes and every client closes the card."""
        await asyncio.sleep(after_seconds)
        ctx = self.ctx
        question_id = str(question["question_id"])
        recommended = question.get("default_recommended_option")
        fallback = (
            f"the recommended option ({recommended})" if recommended else "your best judgement"
        )
        note = (
            f"Nobody answered within {after_seconds} seconds. Do not ask again: continue with "
            f"{fallback} and state that assumption in your answer."
        )
        try:
            await ctx.req.orchestrator.submit_question_answer(
                session_id=ctx.session_id,
                question_id=question_id,
                selected_options=[],
                custom_text=note,
            )
        except KeyError:
            return  # answered in the meantime
        logger.info(
            "Question %s of %s closed unanswered after %ss",
            question_id,
            ctx.session_id,
            after_seconds,
        )
        await self._publish(
            EventType.DECISION_SUBMITTED,
            {"question_id": question_id, "selected_options": [], "custom_text": note},
        )
        await _forget_pending_decisions(ctx.req.db_mgr, ctx.session_id, ctx.session.tenant_org_id)

    def _shown_approval(self, payload: dict[str, Any]) -> dict[str, Any]:
        """An approval request as it is published and stored: the call runs from the model's own
        arguments, never from these."""
        redactor = self.ctx.redactor
        if redactor is None:
            return payload
        shown = dict(payload)
        for field in ("command_or_path", "arguments"):
            if field in shown:
                shown[field] = redact_value(shown[field], redactor.redact_text)
        if "diff" in shown:
            shown["diff"] = redactor.scrub(str(shown["diff"]))
        return shown

    async def _approval_required(self, event: AgentEvent) -> None:
        ctx = self.ctx
        shown = self._shown_approval(event.payload)
        ctx.trace.record_approval_request(shown)
        # Per-org approval policy. The default keeps the human gate; an
        # org can auto-approve or deny named risk levels, and the decision is enforced here on
        # the server, never by prompting the model.
        risk_level = event.payload.get("risk_level")
        action_type = event.payload.get("action_type")
        decision = ctx.governance.approval.decision_for(risk_level)
        if decision == "require_human" and ctx.binding.policy.permission_mode == "bypass":
            # Bypass mode: nothing waits for a person, but the organization's deny list above
            # still wins.
            decision = "auto_approve"
        if decision == "auto_approve" and action_type == PLAN_APPROVAL_ACTION:
            decision = "require_human"  # a plan is a person's to approve, whatever the policy
        await ctx.audit.record_approval_request(
            org_id=ctx.session.tenant_org_id,
            actor_user_id=ctx.session.tenant_user_id,
            session_id=ctx.session_id,
            action_type=action_type,
            risk_level=risk_level,
            decision=decision,
        )
        # `policy_decision` tells transports whether a human must answer or the
        # organization's policy already did; `remember_options` how a "yes" may be remembered.
        remember = offered_options(
            await allowed_scopes(ctx.req.db_mgr, ctx.session.tenant_org_id),
            shown,
            decision,
        )
        if _command_of(shown) != _command_of(event.payload):
            # A rule saved from a redacted command would never match the real one.
            remember = [scope for scope in remember if scope != REPOSITORY]
        approver = approver_of(ctx, event.payload)
        request = {
            **shown,
            "policy_decision": decision,
            "remember_options": remember,
            **({"approver_user_id": approver} if approver else {}),
        }
        if decision not in ("auto_approve", "deny"):
            await self._keep_gate(str(event.payload.get("action_id") or ""), "approval", request)
        await self._publish(EventType.APPROVAL_REQUIRED, request)
        if decision in ("auto_approve", "deny"):
            await self._answer_by_policy(event, decision, risk_level, action_type)
        else:
            await self._open_gate(str(event.payload.get("action_id") or ""), "approval", request)

    async def _answer_by_policy(
        self, event: AgentEvent, decision: str, risk_level: Any, action_type: Any
    ) -> None:
        ctx = self.ctx
        action_id = str(event.payload.get("action_id") or "")
        approved = decision == "auto_approve"
        if action_id:
            await ctx.req.orchestrator.submit_human_approval(
                session_id=ctx.session_id, action_id=action_id, approved=approved
            )
        await ctx.audit.record_approval_decision(
            org_id=ctx.session.tenant_org_id,
            actor_user_id=ctx.session.tenant_user_id,
            session_id=ctx.session_id,
            action_type=action_type,
            risk_level=risk_level,
            approved=approved,
            approved_by=f"policy:{decision}",
        )

    async def _plan_updated(self, event: AgentEvent) -> None:
        payload = self._scrubbed(event.payload)
        tasks = payload.get("tasks", [])

        def keep_checklist(record: SessionRecord) -> None:
            record.checklist = tasks
            if isinstance(record.metadata, dict):
                record.metadata["checklist"] = tasks

        # The turn's own copy too: what follows the turn reads it, not the store again.
        keep_checklist(self.ctx.session)
        await self.ctx.req.store.mutate_session(
            self.ctx.session_id, self.ctx.session.tenant_org_id, keep_checklist
        )
        await self._publish(EventType.PLAN_UPDATED, payload)

    async def _publish_streamed(self, event_type: EventType, payload: dict[str, Any]) -> None:
        await self._publish(event_type, payload)
        self._unpublished[event_type] -= len(str(payload.get("delta") or ""))

    async def live_snapshot(self) -> RunningTurnLive:
        """What the turn has streamed since its last recorded step, exactly through ``seq``.

        Taken while no chunk is being published: text still buffered is left out, since it
        goes out later with a higher sequence, which a tab applies as a live event.
        """
        state = self.ctx.state
        async with self._coalescer.held():
            text = "".join(state.assistant_parts) + "".join(self._step_text_parts)
            reasoning = "".join(state.reasoning_parts[state.reasoning_attached :])
            text = text[: max(0, len(text) - self._unpublished[EventType.TOKEN])]
            reasoning = reasoning[
                : max(0, len(reasoning) - self._unpublished[EventType.REASONING_TOKEN])
            ]
            seq = self.ctx.req.event_bus.latest_seq(self.ctx.session_id)
        return {
            "current_reasoning": reasoning,
            "current_text": text,
            "seq": seq,
            "step_ids": [str(step["id"]) for step in state.executed_tools if step.get("id")],
        }

    async def _answer(self, event: AgentEvent) -> None:
        self.ctx.state.final_answer = str(event.payload.get("content") or "").strip()

    async def _answer_kept(self, _event: AgentEvent) -> None:
        await self.flush()
        self._kept_parts = len(self.ctx.state.assistant_parts)

    async def _status(self, event: AgentEvent) -> None:
        if event.payload.get("discard_partial"):
            del self.ctx.state.assistant_parts[self._kept_parts :]
            self._step_text_parts.clear()
            self.ctx.state.first_token_at = None
        if event.payload.get("status") in ("completed", "waiting"):
            self._commit_step_text()
        refusal = event.payload.pop("refusal", None)
        if event.payload.get("status") == "error":
            self.ctx.state.orchestrator_error = str(event.payload.get("error") or "The turn failed")
            self.ctx.state.orchestrator_refusal = refusal
            if kind := event.payload.get("error_kind"):
                self.ctx.state.orchestrator_error_kind = str(kind)
            if resets := event.payload.get("resets_at"):
                self.ctx.state.orchestrator_resets_at = int(resets)
        if event.payload.get("status") == "waiting":
            self.ctx.state.is_waiting = True
        if event.payload.get("outcome") == COST_LIMIT_STATUS:
            self.ctx.state.cost_limit_reached = True
        await self._publish(EventType.STATUS_CHANGED, event.payload)

    async def _user_steer(self, event: AgentEvent) -> None:
        """A message the person sent during the turn reached the model at this step.

        The session history keeps the order the model saw: the turn so far is saved as one
        assistant entry, then the message, and the rest of the turn becomes the next entry.
        """
        ctx, state = self.ctx, self.ctx.state
        self._commit_step_text()
        # A new request like any other: the long task it joins starts its budgets again.
        await start_task(ctx.req, ctx.session.tenant_org_id)
        content = str(event.payload.get("content") or "")
        author = str(event.payload.get("author_user_id") or ctx.session.tenant_user_id)
        so_far = ChatMessage(
            role="assistant",
            content="".join(state.assistant_parts).strip(),
            reasoning="".join(state.reasoning_parts[state.reasoning_attached :]).strip() or None,
            tool_calls=list(state.executed_tools) or None,
        )
        message_id = str(event.payload.get("message_id") or "")
        message = ChatMessage(
            role="user",
            content=content,
            author_user_id=author,
            name="user_steering",
            message_id=message_id or None,
        )

        def split_turn(record: SessionRecord) -> None:
            if so_far.content or so_far.reasoning or so_far.tool_calls:
                record.conversation_history.append(so_far)
            record.conversation_history.append(message)

        saved = await ctx.req.store.mutate_session(
            ctx.session_id, ctx.session.tenant_org_id, split_turn
        )
        if message_id:
            # Taken by this turn: the end of the turn must not run it again.
            await QueuedMessageStore(ctx.req.db_mgr).mark_taken(
                ctx.session.tenant_org_id, ctx.session_id, message_id
            )
        await GithubWatchStore(ctx.req.db_mgr).person_wrote(
            ctx.session.tenant_org_id, ctx.session_id
        )
        state.earlier_reasoning.extend(state.reasoning_parts)
        state.reasoning_parts.clear()
        state.reasoning_attached = 0
        state.assistant_parts.clear()
        self._kept_parts = 0
        # In place: the running-turn snapshot a reconnecting tab gets shares this list, and the
        # steps before the message are now in the saved history.
        state.executed_tools.clear()
        await self._publish(
            EventType.USER_MESSAGE,
            {
                "message_id": message_id or _new_message_id(),
                "role": "user",
                "content": content,
                "author_user_id": author,
                "turn_index": user_turn_index((saved or ctx.session).conversation_history),
            },
        )

    def _harness_status(self, field: str) -> Handler:
        """An external harness's quota or context breakdown: kept on the trace and shown live."""

        async def publish(event: AgentEvent) -> None:
            spec = self.ctx.binding.policy.harness
            self.ctx.trace.record_harness(field, event.payload)
            await self._publish(
                EventType.HARNESS_STATUS,
                {"kind": spec.kind if spec is not None else "", field: event.payload},
            )

        return publish

    async def _steering_untaken(self, event: AgentEvent) -> None:
        """Messages that arrived as the turn ended: the runner starts them as the next turns
        when this one has finished (``_start_queued_turns``), from the store. One handed to the
        orchestrator without going through the store is recorded there now."""
        ctx = self.ctx
        org = ctx.session.tenant_org_id
        store = QueuedMessageStore(ctx.req.db_mgr)
        known = {m.id for m in await store.pending(org, ctx.session_id)}
        for message in event.payload.get("messages") or []:
            message_id = str(message.get("message_id") or "") or f"msg_{uuid.uuid4().hex[:16]}"
            if message_id in known:
                continue
            await store.add(
                org,
                ctx.session_id,
                message_id,
                str(message.get("content") or ""),
                "steer",
                message.get("author_user_id"),
            )

    async def _post_failure_synthesis(self, event: AgentEvent) -> None:
        state = self.ctx.state
        # An error's partial findings are not an answer the step limit forced: that turn failed.
        state.had_post_failure_synthesis = "error" not in event.payload
        state.synthesis_turns = (
            event.payload.get("turns_taken")
            or event.payload.get("max_turns")
            or self.ctx.effective_max_turns
        )
        await self._publish(EventType.POST_FAILURE_SYNTHESIS, event.payload)
