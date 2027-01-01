"""The records of a turn's tool calls, its subagents' included."""

from __future__ import annotations

from agent_core.subagent_events import CHILD_TOOL_COMPLETED

from api.services.tool_records import CallRecorder
from api.turns.context import TurnContext
from specifications.interfaces.agent import AgentEvent


def call_recorder(ctx: TurnContext) -> CallRecorder:
    by = ctx.binding.policy.attribution
    return CallRecorder(
        db_mgr=ctx.req.db_mgr,
        store=ctx.req.store,
        audit=ctx.audit,
        org_id=ctx.session.tenant_org_id,
        actor_user_id=ctx.session.tenant_user_id,
        session_id=ctx.session_id,
        metadata=ctx.session.metadata,
        agent_id=by.agent_id,
        team_id=by.team_id,
    )


async def record_child_call(ctx: TurnContext, event: AgentEvent) -> None:
    """Record a subagent's completed call, foreground or background, as the turn's own are."""
    if event.event_type != CHILD_TOOL_COMPLETED:
        return
    payload = event.payload
    result, count = str(payload.get("result") or ""), int(payload.get("redacted") or 0)
    if ctx.redactor and (redaction := ctx.redactor.redact(result)):
        result, count = redaction.text, count + redaction.count
    await call_recorder(ctx).record(
        str(payload.get("name") or "unknown"),
        result,
        status=str(payload.get("status") or "completed"),
        duration_ms=int(payload.get("duration_ms") or 0),
        redaction_count=count,
        subagent_id=str(payload.get("subagent_id") or "") or None,
    )
