"""One model call of a turn, or of a subagent it started, counted: on the turn's trace and in
the audit trail."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from api.turns.context import TurnContext


async def record_model_call(ctx: TurnContext, payload: Mapping[str, Any]) -> None:
    ctx.trace.record_model_usage(payload)
    await ctx.audit.record_model_call(
        org_id=ctx.session.tenant_org_id,
        actor_user_id=ctx.session.tenant_user_id,
        session_id=ctx.session_id,
        model=str(payload.get("model") or ctx.effective_model or "unknown"),
        prompt_tokens=int(payload.get("prompt_tokens") or 0),
        completion_tokens=int(payload.get("completion_tokens") or 0),
    )
