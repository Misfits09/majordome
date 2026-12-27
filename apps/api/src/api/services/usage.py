"""The persisted usage ledger.

Every model call becomes a ``usage_events`` row. Budgets, the usage dashboards and the Slack
workspace spend are all computed from it, so they survive restarts and agree across replicas.
Without a database (development) an in-process list stands in.
"""

from __future__ import annotations

import time
import uuid
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import func, literal, select

from api.db.models import UsageEventModel
from specifications.interfaces.llm import UsageEvent

GROUPINGS = ("agent", "credential", "member")
UNATTRIBUTED = "unattributed"


def month_start(now: float | None = None) -> int:
    """Epoch seconds of 00:00 UTC on the first day of the current month."""
    moment = datetime.fromtimestamp(now if now is not None else time.time(), tz=UTC)
    return int(moment.replace(day=1, hour=0, minute=0, second=0, microsecond=0).timestamp())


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

    async def summary(
        self, org_id: str, *, since: int, user_id: str | None = None
    ) -> dict[str, Any]:
        """Tokens and cost since ``since``, in total and per model (own-key calls included)."""
        rows = await self._rows(org_id, since, user_id)
        by_model: dict[str, dict[str, Any]] = {}
        for row in rows:
            entry = by_model.setdefault(
                row["model"], {"prompt_tokens": 0, "completion_tokens": 0, "cost_usd": 0.0}
            )
            entry["prompt_tokens"] += row["prompt_tokens"]
            entry["completion_tokens"] += row["completion_tokens"]
            entry["cost_usd"] = round(entry["cost_usd"] + row["cost_usd"], 6)
        prompt = sum(r["prompt_tokens"] for r in rows)
        completion = sum(r["completion_tokens"] for r in rows)
        return {
            "total_tokens": prompt + completion,
            "prompt_tokens": prompt,
            "completion_tokens": completion,
            "total_cost_usd": round(sum(r["cost_usd"] for r in rows), 4),
            "cache_read_tokens": sum(r["cache_read_tokens"] for r in rows),
            "cache_creation_tokens": sum(r["cache_creation_tokens"] for r in rows),
            "own_key_cost_usd": round(
                sum(r["cost_usd"] for r in rows if r["key_source"] == "user"), 4
            ),
            "calls": len(rows),
            "models": by_model,
        }

    async def grouped(
        self, org_id: str, *, since: int, by: str, user_id: str | None = None
    ) -> list[dict[str, Any]]:
        """Cost, tokens and calls since ``since`` per agent, credential or member.

        Calls from before attribution existed have no agent or credential and are reported
        as ``unattributed``; a member is the requester, else the session's owner.
        """
        if by not in GROUPINGS:
            raise ValueError(f"group by one of {GROUPINGS}")
        totals: dict[str, dict[str, Any]] = {}
        for row in await self._rows(org_id, since, user_id):
            key = {
                "agent": row["agent_id"],
                "credential": row["credential_id"],
                "member": row["requester_user_id"] or row["user_id"],
            }[by] or UNATTRIBUTED
            entry = totals.setdefault(
                key,
                {
                    "key": key,
                    "cost_usd": 0.0,
                    "calls": 0,
                    "prompt_tokens": 0,
                    "completion_tokens": 0,
                },
            )
            entry["cost_usd"] = round(entry["cost_usd"] + row["cost_usd"], 6)
            entry["calls"] += 1
            entry["prompt_tokens"] += row["prompt_tokens"]
            entry["completion_tokens"] += row["completion_tokens"]
        return sorted(totals.values(), key=lambda e: -e["cost_usd"])

    async def session_events(self, org_id: str, session_id: str) -> list[dict[str, Any]]:
        """Every call of one session, oldest first, as plain rows."""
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

    async def _rows(self, org_id: str, since: int, user_id: str | None) -> list[dict[str, Any]]:
        """Calls since ``since``; with ``user_id``, those that person asked for, in their own
        sessions or a colleague's."""
        if self._db is None:
            events: list[Any] = [
                e for e in self._memory if e.org_id == org_id and e.created_at >= since
            ]
        else:
            statement = select(UsageEventModel).where(
                UsageEventModel.org_id == org_id, UsageEventModel.created_at >= since
            )
            if user_id is not None:
                requester = func.coalesce(
                    func.nullif(UsageEventModel.requester_user_id, ""), UsageEventModel.user_id
                )
                statement = statement.where(requester == user_id)
            async with self._db.session(tenant_org_id=org_id) as session:
                events = list((await session.execute(statement)).scalars())
        fields = ("agent_id", "credential_id", "requester_user_id", "user_id")
        return [
            {**_event_row(e), **{f: getattr(e, f, None) for f in fields}}
            for e in events
            if user_id is None or (e.requester_user_id or e.user_id) == user_id
        ]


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
    }
