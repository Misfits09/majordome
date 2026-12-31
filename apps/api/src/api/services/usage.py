"""The persisted usage ledger.

Every model call becomes a ``usage_events`` row. Budgets, the usage dashboards and the Slack
workspace spend are all computed from it, so they survive restarts and agree across replicas.
Without a database (development) an in-process list stands in.
"""

from __future__ import annotations

import time
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import (
    ARRAY,
    ColumnElement,
    Select,
    String,
    any_,
    case,
    func,
    literal,
    literal_column,
    select,
)

from api.db.models import UsageEventModel
from specifications.interfaces.llm import UsageEvent

GROUPINGS = ("agent", "credential", "member")
UNATTRIBUTED = "unattributed"


def month_start(now: float | None = None) -> int:
    """Epoch seconds of 00:00 UTC on the first day of the current month."""
    moment = datetime.fromtimestamp(now if now is not None else time.time(), tz=UTC)
    return int(moment.replace(day=1, hour=0, minute=0, second=0, microsecond=0).timestamp())


@dataclass(frozen=True)
class UsageReport:
    summary: dict[str, Any]
    # The groups of each grouping asked for, the most expensive first.
    groups: dict[str, list[dict[str, Any]]]


class UsageLedger:
    """Append model calls and total them by organization, member or session."""

    def __init__(self, db_mgr: Any = None) -> None:
        self._db = (
            db_mgr if db_mgr is not None and getattr(db_mgr, "session_factory", None) else None
        )
        self._memory: list[UsageEvent] = []

    async def record(self, event: UsageEvent) -> None:
        if self._db is None:
            self._memory.append(event)
            return
        async with self._db.session(tenant_org_id=event.org_id) as session:
            session.add(
                UsageEventModel(
                    id=f"use_{uuid.uuid4().hex[:20]}",
                    org_id=event.org_id,
                    user_id=event.user_id,
                    session_id=event.session_id,
                    model=event.model,
                    prompt_tokens=event.prompt_tokens,
                    completion_tokens=event.completion_tokens,
                    cache_read_tokens=event.cache_read_tokens,
                    cache_creation_tokens=event.cache_creation_tokens,
                    cost_usd=event.cost_usd,
                    key_source=event.key_source,
                    created_at=event.created_at,
                    agent_id=event.agent_id,
                    credential_id=event.credential_id,
                    turn_id=event.turn_id,
                    subagent_id=event.subagent_id,
                    call_role=event.call_role or None,
                    requester_user_id=event.requester_user_id,
                    estimated=event.estimated,
                )
            )

    async def calls_since(self, org_id: str, since: int) -> list[dict[str, Any]]:
        """Who spent what since ``since``, added up per caller, session and hour."""
        who = ("user_id", "requester_user_id", "agent_id", "session_id", "key_source")
        if self._db is None:
            return [
                {**{f: getattr(e, f) for f in who}, "hour": e.created_at - e.created_at % 3600,
                 "cost_usd": e.cost_usd}
                for e in self._memory
                if e.org_id == org_id and e.created_at >= since
            ]  # fmt: skip
        columns = [getattr(UsageEventModel, f) for f in who]
        an_hour = literal(3600, literal_execute=True)
        hour = (UsageEventModel.created_at - UsageEventModel.created_at % an_hour).label("hour")
        statement = (
            select(*columns, hour, func.sum(UsageEventModel.cost_usd).label("cost_usd"))
            .where(UsageEventModel.org_id == org_id, UsageEventModel.created_at >= since)
            .group_by(*columns, hour)
        )
        async with self._db.session(tenant_org_id=org_id) as session:
            return [dict(row) for row in (await session.execute(statement)).mappings()]

    async def report(
        self,
        org_id: str,
        *,
        since: int,
        user_id: str | None = None,
        by: Sequence[str] = (),
    ) -> UsageReport:
        """Tokens and cost since ``since``, in total, per model and for each of ``by`` (agent,
        credential, member); with ``user_id``, of what that person asked for, in their own
        sessions or a colleague's.

        Calls from before attribution existed have no agent or credential and are reported
        as ``unattributed``; a member is the requester, else the session's owner.
        """
        if not set(by) <= set(GROUPINGS):
            raise ValueError(f"group by one of {GROUPINGS}")
        if self._db is None:
            rows = self._memory_totals(org_id, since, user_id, by)
        else:
            statement = _totals_statement(org_id, since, user_id, by)
            async with self._db.session(tenant_org_id=org_id) as session:
                rows = [dict(row) for row in (await session.execute(statement)).mappings()]
        return _as_report(rows, by)

    async def summary(
        self, org_id: str, *, since: int, user_id: str | None = None
    ) -> dict[str, Any]:
        """Tokens and cost since ``since``, in total and per model (own-key calls included)."""
        return (await self.report(org_id, since=since, user_id=user_id)).summary

    async def cost_by_session(self, org_id: str, session_ids: Sequence[str]) -> dict[str, float]:
        """What each of these sessions cost since it began."""
        if self._db is None:
            costs: dict[str, float] = {}
            for event in self._memory:
                key = event.session_id
                if event.org_id == org_id and key and key in session_ids:
                    costs[key] = costs.get(key, 0.0) + event.cost_usd
            return costs
        row = UsageEventModel
        statement = (
            select(row.session_id, func.sum(row.cost_usd))
            .where(
                row.org_id == org_id,
                row.session_id == any_(literal(list(session_ids), ARRAY(String))),
            )
            .group_by(row.session_id)
        )
        async with self._db.session(tenant_org_id=org_id) as session:
            return {key: float(cost) for key, cost in await session.execute(statement)}

    async def session_events(self, org_id: str, session_id: str) -> list[dict[str, Any]]:
        """The calls of one session, oldest first, as plain rows; old ones are summed up per turn
        and day (``calls`` says how many a row is)."""
        if self._db is None:
            return sorted(
                (
                    _event_row(e)
                    for e in self._memory
                    if e.org_id == org_id and e.session_id == session_id
                ),
                key=lambda row: row["created_at"],
            )
        statement = (
            select(UsageEventModel)
            .where(UsageEventModel.org_id == org_id, UsageEventModel.session_id == session_id)
            .order_by(UsageEventModel.created_at)
        )
        async with self._db.session(tenant_org_id=org_id) as session:
            return [_event_row(r) for r in (await session.execute(statement)).scalars()]

    def _memory_totals(
        self, org_id: str, since: int, user_id: str | None, by: Sequence[str]
    ) -> list[dict[str, Any]]:
        """What ``_totals_statement`` answers, from the in-process list."""
        totals: dict[tuple[str, str | None], dict[str, Any]] = {}
        for event in self._memory:
            member = event.requester_user_id or event.user_id
            if event.org_id != org_id or event.created_at < since:
                continue
            if user_id is not None and member != user_id:
                continue
            keys = {
                "total": None,
                "model": event.model,
                "agent": event.agent_id or UNATTRIBUTED,
                "credential": event.credential_id or UNATTRIBUTED,
                "member": member or UNATTRIBUTED,
            }
            for level in ("total", "model", *by):
                entry = totals.setdefault(
                    (level, keys[level]),
                    {"level": level, "key": keys[level], "calls": 0, **dict.fromkeys(_SUMMED, 0)},
                )
                entry["calls"] += 1
                for name in _SUMMED[:-1]:
                    entry[name] += getattr(event, name)
                entry["own_key_cost_usd"] += event.cost_usd if event.key_source == "user" else 0
        return list(totals.values())


_SUMMED = (
    "prompt_tokens",
    "completion_tokens",
    "cache_read_tokens",
    "cache_creation_tokens",
    "cost_usd",
    "own_key_cost_usd",
)


def _totals_statement(
    org_id: str, since: int, user_id: str | None, by: Sequence[str]
) -> Select[Any]:
    """One pass over the calls, one row per group: the total, each model and each of ``by``."""
    usage = UsageEventModel
    member = func.coalesce(func.nullif(usage.requester_user_id, ""), usage.user_id)

    def named(column: ColumnElement[Any]) -> ColumnElement[Any]:
        return func.coalesce(func.nullif(column, ""), UNATTRIBUTED)

    picked = select(
        usage.model,
        named(usage.agent_id.expression).label("agent"),
        named(usage.credential_id.expression).label("credential"),
        named(member).label("member"),
        func.coalesce(usage.daily_calls, 1).label("calls"),
        *(getattr(usage, name) for name in _SUMMED[:-1]),
        case((usage.key_source == "user", usage.cost_usd), else_=0.0).label("own_key_cost_usd"),
    ).where(usage.org_id == org_id, usage.created_at >= since)
    if user_id is not None:
        picked = picked.where(member == user_id)
    calls = picked.subquery("calls")
    levels = ("model", *by)
    return select(
        case(
            *((func.grouping(calls.c[level]) == 0, level) for level in levels), else_="total"
        ).label("level"),
        func.coalesce(*(calls.c[level] for level in levels), None).label("key"),
        func.coalesce(func.sum(calls.c.calls), 0).label("calls"),
        *(func.coalesce(func.sum(calls.c[name]), 0).label(name) for name in _SUMMED),
    ).group_by(func.grouping_sets(literal_column("()"), *(calls.c[level] for level in levels)))


def _as_report(rows: Sequence[Mapping[str, Any]], by: Sequence[str]) -> UsageReport:
    total: Mapping[str, Any] = next(
        (row for row in rows if row["level"] == "total"), {"calls": 0, **dict.fromkeys(_SUMMED, 0)}
    )

    def of(level: str) -> list[dict[str, Any]]:
        """The groups of one level, the most expensive first."""
        groups = [
            {
                "key": row["key"],
                "cost_usd": round(float(row["cost_usd"]), 6),
                "calls": int(row["calls"]),
                "prompt_tokens": int(row["prompt_tokens"]),
                "completion_tokens": int(row["completion_tokens"]),
            }
            for row in rows
            if row["level"] == level
        ]
        return sorted(groups, key=lambda group: (-group["cost_usd"], group["key"]))

    shown = ("prompt_tokens", "completion_tokens", "cost_usd")
    return UsageReport(
        summary={
            "total_tokens": int(total["prompt_tokens"]) + int(total["completion_tokens"]),
            "prompt_tokens": int(total["prompt_tokens"]),
            "completion_tokens": int(total["completion_tokens"]),
            "total_cost_usd": round(float(total["cost_usd"]), 4),
            "cache_read_tokens": int(total["cache_read_tokens"]),
            "cache_creation_tokens": int(total["cache_creation_tokens"]),
            "own_key_cost_usd": round(float(total["own_key_cost_usd"]), 4),
            "calls": int(total["calls"]),
            "models": {
                group["key"]: {name: group[name] for name in shown} for group in of("model")
            },
        },
        groups={level: of(level) for level in by},
    )


def _event_row(event: Any) -> dict[str, Any]:
    """A ledger call, from the stored row or the in-process event, as the plain row totals use."""
    return {
        "model": event.model,
        "prompt_tokens": event.prompt_tokens,
        "completion_tokens": event.completion_tokens,
        "cache_read_tokens": event.cache_read_tokens,
        "cache_creation_tokens": event.cache_creation_tokens,
        "cost_usd": event.cost_usd,
        "key_source": event.key_source,
        "created_at": event.created_at,
        "calls": getattr(event, "daily_calls", None) or 1,
    }
