"""What was already spent in the current window of a limit added today, from the ledger."""

from __future__ import annotations

import time
from typing import Any

from api.services.personas import agent_owner
from api.services.spend_limits import SpendLimit, applicable, window
from api.services.usage import UsageLedger
from specifications.interfaces.llm import ModelScope


async def window_spend(
    db_mgr: Any, ledger: UsageLedger, limit: SpendLimit, now: float | None = None
) -> dict[tuple[str, int], float]:
    """Spend by (subject key, bucket), each call counted as a reservation made then would have."""
    if limit.period == "turn":
        return {}  # a turn's window is that turn alone
    at = time.time() if now is None else now
    calls = await ledger.calls_since(limit.org_id, window(limit.period, at).since)
    teams = await _agent_teams(db_mgr, limit, calls)
    spent: dict[tuple[str, int], float] = {}
    for call in calls:
        scope = ModelScope(
            org_id=limit.org_id,
            user_id=call["user_id"],
            session_id=call["session_id"],
            requester_user_id=call["requester_user_id"],
            agent_id=call["agent_id"],
            team_id=teams.get(call["agent_id"]),
        )
        for item in applicable([limit], scope, call["key_source"]):
            key = (item.subject_key, window(limit.period, call["hour"]).current)
            spent[key] = spent.get(key, 0.0) + float(call["cost_usd"])
    return {key: value for key, value in spent.items() if value > 0}


async def _agent_teams(
    db_mgr: Any, limit: SpendLimit, calls: list[dict[str, Any]]
) -> dict[str | None, str | None]:
    """The team each agent's calls count for (the ledger names the agent, not its team)."""
    if limit.subject_kind != "team":
        return {}
    teams: dict[str | None, str | None] = {}
    for agent_id in {call["agent_id"] for call in calls if call["agent_id"]}:
        owner = await agent_owner(db_mgr, limit.org_id, agent_id)
        teams[agent_id] = owner.team_id if owner is not None else None
    return teams
