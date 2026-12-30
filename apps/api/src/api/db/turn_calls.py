"""The tool calls of a turn: rows while it runs or once it was cut off, a list on its trace once it
ended (see ``TurnToolCallModel``). Whoever reads a trace gets both, as one list."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from sqlalchemy import Select, delete, func, insert, literal, select
from sqlalchemy.dialects.postgresql import JSONB, aggregate_order_by
from sqlalchemy.ext.asyncio import AsyncSession

from .models import TurnToolCallModel, TurnTraceModel


def select_traces_with_calls() -> Select[TurnTraceModel, list[dict[str, Any]] | None]:
    """Traces with the calls recorded so far. One statement: a turn that ends between two would
    have its calls in neither."""
    recorded = (
        select(func.jsonb_agg(aggregate_order_by(TurnToolCallModel.call, TurnToolCallModel.id)))
        .where(TurnToolCallModel.trace_id == TurnTraceModel.id)
        .correlate(TurnTraceModel)
        .scalar_subquery()
    )
    return select(TurnTraceModel, recorded)


def merge_calls(
    stored: Sequence[dict[str, Any]] | None, recorded: Sequence[dict[str, Any]] | None
) -> list[dict[str, Any]]:
    """``stored`` holds the calls of an ended turn, or those of one that an earlier release ran."""
    calls = list(stored or [])
    known = {call.get("id") for call in calls} - {None}
    return calls + [call for call in recorded or [] if call.get("id") not in known]


async def record_call(session: AsyncSession, trace_id: str, call: Mapping[str, Any]) -> None:
    await session.execute(
        insert(TurnToolCallModel).from_select(
            ["trace_id", "org_id", "call"],
            select(TurnTraceModel.id, TurnTraceModel.org_id, literal(dict(call), JSONB)).where(
                TurnTraceModel.id == trace_id
            ),
        )
    )


async def forget_recorded_calls(session: AsyncSession, trace_id: str) -> None:
    await session.execute(delete(TurnToolCallModel).where(TurnToolCallModel.trace_id == trace_id))
