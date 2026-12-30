"""Token usage and spend, from the usage ledger."""

import logging
from collections.abc import Sequence
from typing import Any

from agent_core.context import ContextManager
from fastapi import (
    APIRouter,
    HTTPException,
    Request,
)

from api.auth.access import _check_session_access, _get_request_identity
from api.auth.roles import is_admin
from api.bootstrap.runtime import default_model
from api.db.store import TurnTraceStore, TurnUsage
from api.services.session_usage import (
    ActiveContextModel,
    SessionUsage,
    TurnWindow,
    summarize_session_usage,
)
from api.services.settings import load_org_config
from api.services.turn_service import context_ratios
from api.services.usage import UsageLedger, month_start
from specifications.interfaces.agent import GenerationParams
from specifications.interfaces.session import SessionRecord

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/v1", tags=["Sessions & Telemetry"])


def _usage_ledger(request: Request) -> UsageLedger:
    ledger: UsageLedger | None = getattr(request.app.state, "usage_ledger", None)
    return (
        ledger
        if ledger is not None
        else UsageLedger(getattr(request.app.state, "db_manager", None))
    )


@router.get("/settings/org/usage")
async def get_org_usage_telemetry(request: Request) -> dict[str, Any]:
    """This month's token and dollar spend for the organization, from the persisted ledger,
    in total and grouped by agent; administrators also get it grouped by credential and member."""
    org_id, _, roles = _get_request_identity(request)
    since = month_start()
    ledger = _usage_ledger(request)
    summary = await ledger.summary(org_id, since=since)
    answer: dict[str, Any] = {
        "tenant_org_id": org_id,
        "period_start": since,
        **summary,
        "by_agent": await ledger.grouped(org_id, since=since, by="agent"),
    }
    # Who spent what, and on whose key, is the administrators' to see.
    if is_admin(roles):
        answer["by_credential"] = await ledger.grouped(org_id, since=since, by="credential")
        answer["by_member"] = await ledger.grouped(org_id, since=since, by="member")
    return answer


@router.get("/settings/user/usage")
async def get_user_usage_telemetry(request: Request) -> dict[str, Any]:
    """This month's personal token and cost usage, from the persisted ledger."""
    org_id, user_id, _ = _get_request_identity(request)
    since = month_start()
    summary = await _usage_ledger(request).summary(org_id, since=since, user_id=user_id)
    return {
        "tenant_user_id": user_id,
        "period_start": since,
        **summary,
        "recent_turns_count": summary["calls"],
    }


def _measured_call(call: dict[str, Any]) -> tuple[int, str | None] | None:
    prompt_toks = call.get("prompt_tokens")
    if not isinstance(prompt_toks, int) or prompt_toks <= 0:
        return None
    model = call.get("model")
    return prompt_toks, model if isinstance(model, str) and model else None


def _extract_tokens_from_traces_or_events(
    traces: Sequence[Any] | None,
    events: Sequence[Any] | None,
) -> tuple[int, str | None]:
    """The prompt size of the latest agent step, and the model that call ran on."""
    for trace in reversed(traces or []):
        calls = (trace.tokens or {}).get("calls", []) if isinstance(trace.tokens, dict) else []
        for call in reversed(calls):
            if call.get("role") == "react" and (found := _measured_call(call)):
                return found
        if calls and (found := _measured_call(calls[-1])):
            return found
    for ev in reversed(events or []):
        if found := _measured_call(ev):
            return found
    return 0, None


async def _resolve_session_active_context(
    record: SessionRecord,
    org_id: str,
    db_mgr: Any,
    request: Request,
    traces: Sequence[Any] | None = None,
    events: Sequence[Any] | None = None,
) -> ActiveContextModel:
    metadata = record.metadata if isinstance(record.metadata, dict) else {}
    saved_raw = metadata.get("active_context")
    saved_model = saved_raw.get("model") if isinstance(saved_raw, dict) else None
    counted, measured_model = _extract_tokens_from_traces_or_events(traces, events)
    # The figure is the prompt of one call: its window is that call's model's (an agent's or a
    # route's may differ from the selection). The selection lives in the metadata; a record
    # has no such attribute, so every session was read against the platform default's window.
    model_id = saved_model or measured_model or metadata.get("selected_model") or default_model()
    ctx_mgr = getattr(request.app.state, "context_manager", None) or ContextManager()
    models_cfg: dict[str, Any] = {}
    if db_mgr is not None:
        models_cfg = (await load_org_config(db_mgr, org_id, "models"))[0]
    windows = models_cfg.get("context_windows")
    ratios = context_ratios(models_cfg)
    figures = ctx_mgr.figures(
        model_id,
        GenerationParams(
            max_tokens=int(models_cfg.get("max_tokens") or 0),
            context_windows=tuple(windows.items()) if isinstance(windows, dict) else (),
            context_target_tokens=int(models_cfg.get("context_target_tokens") or 0),
            context_prune_ratio=ratios["context_prune_ratio"],
            context_compact_ratio=ratios["context_compact_ratio"],
        ),
    )

    if isinstance(saved_raw, dict):
        try:
            saved = ActiveContextModel.model_validate(saved_raw)
            # A snapshot from before the model was recorded is bounded by the limit saved with it.
            bound = figures["context_limit"] if saved_model else saved.limit
            if saved.tokens <= bound or not (traces or events):
                return saved
        except Exception:
            pass

    return ActiveContextModel(
        tokens=counted,
        limit=figures["context_limit"],
        model_limit=figures["context_model_limit"],
        target_tokens=figures["context_target_tokens"],
        source=figures["context_source"],
        tier2_tokens=figures["context_tier2_tokens"],
        tier3_tokens=figures["context_tier3_tokens"],
    )


@router.get("/sessions/{session_id}/usage", response_model=SessionUsage)
async def get_session_usage(session_id: str, request: Request) -> SessionUsage:
    """Tokens and cost of one session: in total, per turn and per model.

    From the usage ledger, which records each model call as it happens, so a turn that is still
    running is included. Per-turn figures need the PostgreSQL store (they come from the turns'
    start times); without it only the totals are returned.
    """
    org_id, user_id, roles = _get_request_identity(request)
    store = request.app.state.session_store
    record = await store.get_session(session_id, include_history=False)
    # Row-level security already hides another organization's session from the real store; checked
    # here too so the answer never depends on that alone, and reads as "no such session".
    if record is None or record.tenant_org_id != org_id:
        raise HTTPException(status_code=404, detail="Session not found")
    _check_session_access(record, user_id, roles)

    windows: list[TurnWindow] = []
    traces: list[TurnUsage] = []
    db_mgr = getattr(request.app.state, "db_manager", None)
    if db_mgr is not None:
        traces = await TurnTraceStore(db_mgr).usage_of_session(session_id, org_id)
        windows = [
            TurnWindow(
                t.turn_index,
                t.started_at,
                t.ended_at,
                t.status,
                t.tokens.get("metrics"),
            )
            for t in traces
        ]
    events = await _usage_ledger(request).session_events(org_id, session_id)
    active_ctx = await _resolve_session_active_context(
        record, org_id, db_mgr, request, traces=traces, events=events
    )
    return summarize_session_usage(session_id, events, windows, active_context=active_ctx)
