"""What happens after the model stops: recording the answer, the trace and the follow-ups."""

from __future__ import annotations

import time
from typing import Any

from agent_core.context import threshold

from api.services.memory import MemoryService, write_session_summary
from api.services.metrics import record_turn
from api.services.settings import effective_settings
from api.services.shutdown import is_shutting_down
from api.services.title import apply_ai_title
from api.services.turn_trace import (
    INTERRUPTED_TURN_ERROR,
    TURN_STATUS_COMPLETED,
    TURN_STATUS_ERROR,
    TURN_STATUS_INTERRUPTED,
    persist_turn_trace,
    user_turn_index,
)
from api.turns.context import TurnContext, TurnRequest, TurnState
from api.turns.followup import EARLIER_REQUESTS, suggest_followup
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


async def record_answer(ctx: TurnContext) -> str:
    """Append the assistant's answer to the session history and announce completion.

    Raises when the orchestrator failed before producing anything usable: that is a failed
    turn, not an empty answer.
    """
    state, req = ctx.state, ctx.req
    streamed = "".join(state.assistant_parts).strip()
    content = state.final_answer if state.final_answer is not None else streamed
    # An external agent reads its own command output unfiltered: what it quotes is filtered
    # here. No generic pattern, so an answer's code is never rewritten.
    content = ctx.redactor.scrub(content) if ctx.redactor else content
    if state.orchestrator_error:
        failure: Exception = (
            ModelExecutionError(state.orchestrator_error, state.orchestrator_refusal)
            if state.orchestrator_refusal is not None
            else HarnessUnavailableError(
                state.orchestrator_error_kind,
                state.orchestrator_error,
                resets_at=state.orchestrator_resets_at,
            )
            if state.orchestrator_error_kind in HARNESS_ERROR_KINDS
            else RuntimeError(state.orchestrator_error)
        )
        # A harness refusal (a forbidden model, a spent limit) fails the turn whatever it
        # streamed before it was stopped: that text is not an answer to keep.
        if not content or isinstance(failure, HarnessUnavailableError):
            raise failure
        state.turn_error = failure
    # What came before each call is saved with that call; the answer keeps what followed.
    reasoning = "".join(state.reasoning_parts[state.reasoning_attached :]).strip()
    reasoning = ctx.redactor.scrub(reasoning) if ctx.redactor else reasoning

    ctx_stats = await _extract_turn_context_stats(ctx, ctx.session.conversation_history)

    # Atomic: the title task writes the same record while the turn is finishing.

    def append_answer(record: SessionRecord) -> None:
        if state.had_post_failure_synthesis:
            record.conversation_history.append(
                ChatMessage(
                    role="system",
                    content=f"⚡ Turn Budget Exceeded ({state.synthesis_turns} turns) — Synthesizing final answer from gathered context...",
                )
            )
        record.conversation_history.append(
            ChatMessage(
                role="assistant",
                content=content,
                reasoning=reasoning or None,
                tool_calls=state.executed_tools or None,
            )
        )
        if getattr(state, "is_waiting", False):
            wait_msg = getattr(state, "wait_summary", None) or (
                f"Waiting for {getattr(state, 'wait_target', 'external event')}. Durable wait registered; turn paused."
            )
            record.conversation_history.append(
                ChatMessage(
                    role="system",
                    content=wait_msg,
                )
            )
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
    status = "waiting" if getattr(state, "is_waiting", False) else "completed"
    msg = (
        "Paused waiting for external condition."
        if getattr(state, "is_waiting", False)
        else "Agent turn complete."
    )
    await req.event_bus.publish(
        SessionEvent(
            session_id=ctx.session_id,
            event_type=EventType.STATUS_CHANGED,
            payload={
                "status": status,
                "message": msg,
                "final": True,
                **ctx_stats,
                "cost_usd": round(ctx.trace.cost_usd, 6),
            },
        )
    )
    return content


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
    reasoning = "".join([*state.earlier_reasoning, *state.reasoning_parts])
    if state.open_decision is not None and is_shutting_down():
        # Cancelled by a restart while waiting on a person: this turn did not complete. It
        # stays interrupted with its question, which the cockpit shows again.
        finished = trace.finish(
            status=TURN_STATUS_INTERRUPTED, error=INTERRUPTED_TURN_ERROR, reasoning=reasoning
        )
    else:
        finished = trace.finish(
            status=TURN_STATUS_ERROR if state.turn_error else TURN_STATUS_COMPLETED,
            error=str(state.turn_error) if state.turn_error else None,
            reasoning=reasoning,
        )
    await persist_turn_trace(db_mgr, finished)


async def housekeeping(req: TurnRequest, state: TurnState) -> None:
    """Turn metrics, then (for a turn that did not fail) memory distillation and AI titling."""
    # TTFT / turn-class histogram: a turn that ran any tool is sandbox-class;
    # a pure-answer turn is conversational.
    record_turn(
        "sandbox" if state.executed_tools else "conversational",
        max(0.0, time.monotonic() - state.started_at),
        (state.first_token_at - state.started_at) if state.first_token_at is not None else None,
    )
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
