"""What happens after the model stops: recording the answer, the trace and the follow-ups."""

from __future__ import annotations

import time
from typing import Any

from agent_core.context import threshold

from api.services.interrupted_work import drop_saved_work
from api.services.memory import MemoryService, write_session_summary
from api.services.metrics import record_turn
from api.services.settings import effective_settings
from api.services.title import apply_ai_title
from api.services.turn_trace import (
    INTERRUPTED_TURN_ERROR,
    TAKEN_OVER_TURN_ERROR,
    persist_turn_trace,
    user_turn_index,
)
from api.turns.context import TurnContext, TurnRequest, TurnState
from api.turns.followup import EARLIER_REQUESTS, suggest_followup
from api.turns.outcome import ENDINGS, Outcome
from api.turns.shared import platform_default_model
from specifications.interfaces.events import EventType, SessionEvent
from specifications.interfaces.harness import HARNESS_ERROR_KINDS, HarnessUnavailableError
from specifications.interfaces.llm import ChatMessage, ModelExecutionError
from specifications.interfaces.session import SessionRecord


async def _extract_turn_context_stats(
    ctx: TurnContext, history: list[ChatMessage]
) -> dict[str, Any]:
    mgr = ctx.req.orchestrator.context_manager
    model_id = ctx.effective_model
    models_cfg = await effective_settings(ctx.req.db_mgr, ctx.session.tenant_org_id, "models")
    raw_overrides = models_cfg.get("context_windows")
    overrides = tuple(raw_overrides.items()) if isinstance(raw_overrides, dict) else ()
    limit_info = mgr.resolve_context_limit(model_id, overrides)
    target_tokens = int(models_cfg.get("context_target_tokens") or 0)
    effective_limit = (
        min(limit_info.tokens, target_tokens) if target_tokens > 0 else limit_info.tokens
    )
    reserve_tokens = min(16_384, effective_limit // 4)

    # Measured by the provider on the turn's last step; counted locally when it reported none.
    tokens_count = ctx.trace.last_prompt_tokens() if ctx.trace else 0
    if not tokens_count and history:
        tokens_count = mgr.count_tokens(model_id, history)

    return {
        "context_tokens": tokens_count,
        "context_limit": effective_limit,
        "context_model_limit": limit_info.tokens,
        "context_target_tokens": target_tokens,
        "context_source": limit_info.source,
        "context_tier2_tokens": threshold(
            effective_limit, mgr.tier2_threshold_ratio, reserve_tokens
        ),
        "context_tier3_tokens": threshold(
            effective_limit, mgr.tier3_threshold_ratio, reserve_tokens
        ),
    }


STOPPED_NOTE = "The turn was stopped. What the agent had done until then is kept."
STOPPED_BEFORE_NOTE = "The turn was stopped before the agent started on it."


def failure_of_stream(state: TurnState) -> Exception:
    """The error the orchestrator reported, as the exception it was."""
    error = state.orchestrator_error or "The turn failed"
    if state.orchestrator_refusal is not None:
        return ModelExecutionError(error, state.orchestrator_refusal)
    if state.orchestrator_error_kind in HARNESS_ERROR_KINDS:
        return HarnessUnavailableError(
            state.orchestrator_error_kind, error, resets_at=state.orchestrator_resets_at
        )
    if state.orchestrator_error_kind == "provider":
        return ModelExecutionError(error)
    return RuntimeError(error)


def work_entries(
    state: TurnState, ctx: TurnContext | None, *, always: bool = False
) -> list[ChatMessage]:
    """The assistant entry of what the turn said and did; none when it did nothing, unless the
    turn is one that answers (``always``)."""
    streamed = "".join(state.assistant_parts).strip()
    content = state.final_answer if state.final_answer is not None else streamed
    # What came before each call is saved with that call; the answer keeps what followed.
    reasoning = "".join(state.reasoning_parts[state.reasoning_attached :]).strip()
    if ctx is not None and ctx.redactor:
        # An external agent reads its own command output unfiltered: what it quotes is filtered
        # here. No generic pattern, so an answer's code is never rewritten.
        content, reasoning = ctx.redactor.scrub(content), ctx.redactor.scrub(reasoning)
    if not (always or content or reasoning or state.executed_tools):
        return []
    return [
        ChatMessage(
            role="assistant",
            content=content,
            reasoning=reasoning or None,
            tool_calls=state.executed_tools or None,
        )
    ]


def _remark(state: TurnState, outcome: Outcome) -> str:
    """The platform's own line under the turn's work, for an ending that needs one."""
    if outcome is Outcome.WAITING:
        return state.wait_summary or (
            f"Waiting for {state.wait_target or 'external event'}. Durable wait registered; "
            "turn paused."
        )
    return STOPPED_NOTE if outcome is Outcome.CANCELLED else ""


async def record_answer(ctx: TurnContext, outcome: Outcome) -> str:
    """Append what the turn came to to the session history and announce how it ended."""
    state, req = ctx.state, ctx.req
    work = work_entries(state, ctx, always=outcome is not Outcome.CANCELLED)
    remark = _remark(state, outcome)
    ctx_stats = await _extract_turn_context_stats(ctx, ctx.session.conversation_history)

    # Atomic: the title task writes the same record while the turn is finishing.

    def append_answer(record: SessionRecord) -> None:
        drop_saved_work(record, ctx.trace.trace_id)
        if outcome is Outcome.STEP_LIMIT:
            record.conversation_history.append(
                ChatMessage(
                    role="system",
                    content=f"⚡ Turn Budget Exceeded ({state.synthesis_turns} turns) — Synthesizing final answer from gathered context...",
                )
            )
        record.conversation_history.extend(work)
        if remark:
            record.conversation_history.append(ChatMessage(role="system", content=remark))
        if not isinstance(record.metadata, dict):
            record.metadata = {}
        record.metadata["active_context"] = {
            # The model the turn ran on: its window, not the session's selection, bounds the figure.
            "model": ctx.effective_model,
            "tokens": ctx_stats["context_tokens"],
            "limit": ctx_stats["context_limit"],
            "model_limit": ctx_stats["context_model_limit"],
            "target_tokens": ctx_stats["context_target_tokens"],
            "source": ctx_stats["context_source"],
            "tier2_tokens": ctx_stats["context_tier2_tokens"],
            "tier3_tokens": ctx_stats["context_tier3_tokens"],
        }

    await req.store.mutate_session(ctx.session_id, ctx.session.tenant_org_id, append_answer)
    await _announce_end(req, outcome, {**ctx_stats, "cost_usd": round(ctx.trace.cost_usd, 6)})
    return str(work[0].content or "") if work else ""


async def record_stop(
    req: TurnRequest, state: TurnState, org_id: str, ctx: TurnContext | None
) -> None:
    """Say, in the history and to the clients, that a turn was stopped before it began."""
    if not (req.synthetic_prompt or req.resume_attempt):
        note = ChatMessage(role="system", content=STOPPED_BEFORE_NOTE)
        await req.store.mutate_session(
            req.session_id, org_id, lambda record: record.conversation_history.append(note)
        )
    await _announce_end(req, Outcome.CANCELLED, {})


async def _announce_end(req: TurnRequest, outcome: Outcome, figures: dict[str, Any]) -> None:
    ending = ENDINGS[outcome]
    await req.event_bus.publish(
        SessionEvent(
            session_id=req.session_id,
            event_type=EventType.STATUS_CHANGED,
            payload={
                "status": ending.status,
                "outcome": outcome.value,
                "message": ending.message,
                "final": True,
                **figures,
            },
        )
    )


async def publish_followup(ctx: TurnContext, answer: str) -> None:
    """Offer the likely next instruction, unless the member turned suggestions off. A turn
    with none clears the previous one, which a reload would otherwise show again."""
    if getattr(ctx.state, "is_continuation", False) or getattr(ctx.state, "is_waiting", False):
        return
    req, session = ctx.req, ctx.session
    prefs = await effective_settings(
        req.db_mgr, session.tenant_org_id, "user_preferences", session.tenant_user_id
    )
    if not prefs.get("suggest_next_questions", True):
        return
    router = ctx.state.router
    model = router.model_for("suggest") if router is not None else ctx.effective_model
    suggestion = await suggest_followup(
        req.orchestrator.gateway,
        model,
        req.prompt,
        answer,
        ctx.state.executed_tools,
        earlier_requests=_earlier_requests(session, req.prompt),
    )

    def keep_suggestion(record: SessionRecord) -> None:
        if not isinstance(record.metadata, dict):
            record.metadata = {}
        if record.is_processing:
            return  # The next turn runs already, and will have its own.
        if suggestion:
            record.metadata["suggested_followup"] = suggestion
        else:
            record.metadata.pop("suggested_followup", None)

    await req.store.mutate_session(ctx.session_id, session.tenant_org_id, keep_suggestion)
    if not suggestion:
        return
    await req.event_bus.publish(
        SessionEvent(
            session_id=ctx.session_id,
            event_type=EventType.FOLLOWUP_SUGGESTION,
            payload={"suggestion": suggestion},
        )
    )


def _earlier_requests(session: SessionRecord, prompt: str) -> list[str]:
    """The person's requests before this turn's, most recent last."""
    requests = [
        m.content
        for m in session.conversation_history or []
        if m.role == "user" and isinstance(m.content, str) and m.content.strip()
    ]
    if requests and requests[-1] == prompt:
        requests.pop()
    return requests[-EARLIER_REQUESTS:]


async def persist_trace(state: TurnState, db_mgr: Any) -> None:
    """Exactly one trace per turn, whatever the outcome.

    The turn's transcript lives in the session history, but its tool calls, touched files and
    gates would otherwise be lost with the socket stream.
    """
    trace = state.trace
    if trace is None:
        return
    outcome = state.outcome or Outcome.FAILED
    interrupted = outcome is Outcome.INTERRUPTED
    error = str(state.turn_error) if state.turn_error else None
    if interrupted:
        # It stays with its question, which the cockpit shows again, or is resumed when it had none.
        error = INTERRUPTED_TURN_ERROR
    elif outcome is Outcome.SUPERSEDED:
        error = TAKEN_OVER_TURN_ERROR
    finished = trace.finish(
        status=ENDINGS[outcome].trace_status,
        error=error,
        reasoning="".join([*state.earlier_reasoning, *state.reasoning_parts]),
        outcome=None if interrupted else outcome.value,
    )
    await persist_turn_trace(db_mgr, finished)


def record_metrics(state: TurnState) -> None:
    # TTFT / turn-class histogram: a turn that ran any tool is sandbox-class;
    # a pure-answer turn is conversational.
    record_turn(
        "sandbox" if state.executed_tools else "conversational",
        max(0.0, time.monotonic() - state.started_at),
        (state.first_token_at - state.started_at) if state.first_token_at is not None else None,
    )


async def housekeeping(req: TurnRequest, state: TurnState) -> None:
    """Memory distillation and AI titling, for a turn that reached an answer."""
    if state.turn_error or getattr(state, "is_continuation", False):
        return
    session = await req.store.get_session(req.session_id)
    if not session:
        return
    router, fallback = (
        state.router,
        state.effective_model or platform_default_model(req.orchestrator),
    )
    if req.db_mgr is not None:
        # Distillation is auxiliary work, so route it to the "summarize" model (a fast/cheap
        # model under balanced/economy modes).
        await write_session_summary(
            memory_service=MemoryService(req.db_mgr),
            gateway=req.orchestrator.gateway,
            model=router.model_for("summarize") if router is not None else fallback,
            session_id=req.session_id,
            org_id=session.tenant_org_id,
            conversation=session.conversation_history,
            turn_index=user_turn_index(session.conversation_history),
        )
    # AI titling: one cheap structured call on the first turn, only while
    # the title is still a placeholder / heuristic value, and never over a user rename.
    # Best-effort: it cannot fail the turn.
    await apply_ai_title(
        store=req.store,
        event_bus=req.event_bus,
        gateway=req.orchestrator.gateway,
        model=router.model_for("suggest") if router is not None else fallback,
        session=session,
    )
