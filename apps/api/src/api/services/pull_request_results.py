"""What became of the pull requests the agent opened, and what each cost.

A row is written when a session opens a pull request and closed by the forge's own webhook (or by
whoever looks at the branch in the cockpit). Nothing was recorded before
``organizations.results_since``: a report says from when it knows, never zero for what it does not.

A conversation's cost is shared evenly between the pull requests it opened, so that groups add up
to the total. Results are reported by mission, agent and team, never by person: the missions and
agents that belong to one member are counted together.
"""

from __future__ import annotations

import logging
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from statistics import median
from typing import Any

from sqlalchemy import ARRAY, String, and_, any_, func, literal, or_, select, update
from sqlalchemy.dialects.postgresql import insert

from api.db.models import OpenedPullRequestModel, OrganizationModel
from api.services.mission_records import MISSION_ID_KEY
from api.services.missions import MissionStore
from api.services.ownership import team_of
from api.services.personas import shared_agents
from api.services.teams import list_teams
from api.services.usage import UsageLedger
from specifications.interfaces.git import RepoEvent

logger = logging.getLogger(__name__)

NONE = "none"
OTHER = "other"


@dataclass(frozen=True)
class OpenedPullRequest:
    org_id: str
    forge: str
    repository: str
    number: int
    url: str
    session_id: str
    opened_at: int
    mission_id: str | None = None
    agent_id: str | None = None
    team_id: str | None = None
    state: str = "open"
    closed_at: int | None = None
    id: str = field(default_factory=lambda: f"pr_{uuid.uuid4().hex[:20]}")


# Without a database: this process's own, from its start.
_memory: list[OpenedPullRequest] = []
_memory_since = int(time.time())


def reset_memory() -> None:
    _memory.clear()


def forge_of_url(url: str) -> str:
    """The forge a pull request's address belongs to, by its form (hosts may be anyone's)."""
    if "/-/merge_requests/" in url:
        return "gitlab"
    return "bitbucket" if "/pull-requests/" in url else "github"


async def record_opened(
    db_mgr: Any,
    org_id: str,
    session_id: str,
    metadata: Mapping[str, Any] | None,
    pull: tuple[str, int],
    url: str,
    *,
    agent_id: str | None = None,
    team_id: str | None = None,
) -> None:
    """A session opened ``pull``, for its mission if it runs one. Never raises: the pull request
    is open whether or not it is counted."""
    try:
        mission_id = str((metadata or {}).get(MISSION_ID_KEY) or "") or None
        if mission_id:
            mission = await MissionStore(db_mgr).get(org_id, mission_id)
            team_id = mission.team_id if mission is not None and mission.team_id else team_id
        opened = OpenedPullRequest(
            org_id=org_id, forge=forge_of_url(url), repository=pull[0], number=pull[1], url=url,
            session_id=session_id, opened_at=int(time.time()), mission_id=mission_id,
            agent_id=agent_id, team_id=team_id,
        )  # fmt: skip
        await _insert(db_mgr, opened)
    except Exception as err:
        logger.warning("Could not record pull request %s of %s: %s", url, session_id, err)


async def _insert(db_mgr: Any, opened: OpenedPullRequest) -> None:
    if db_mgr is None:
        if not any(_is(known, opened) for known in _memory):
            _memory.append(opened)
        return
    async with db_mgr.session(tenant_org_id=opened.org_id) as session:
        await session.execute(
            insert(OpenedPullRequestModel).values(**vars(opened)).on_conflict_do_nothing()
        )


def _is(known: OpenedPullRequest, other: OpenedPullRequest) -> bool:
    return (known.org_id, known.forge, known.repository.lower(), known.number) == (
        other.org_id, other.forge, other.repository.lower(), other.number,
    )  # fmt: skip


async def note_repo_event(db_mgr: Any, org_id: str, event: RepoEvent) -> None:
    """A forge says a pull request was merged, closed or opened again, a draft too. Never raises:
    the webhook has more to do."""
    if not event.pr_numbers:
        return
    pull = (event.forge, event.repo_full_name, event.pr_numbers[0])
    if event.kind == "pull_request.closed":
        state = "merged" if event.outcome == "merged" else "closed"
        await note_state(db_mgr, org_id, *pull, state, at=int(time.time()))
    elif event.kind == "pull_request.reopened":
        await note_state(db_mgr, org_id, *pull, "open")


async def note_state(
    db_mgr: Any,
    org_id: str,
    forge: str,
    repository: str,
    number: int,
    state: str,
    *,
    at: int | None = None,
) -> None:
    """``at``: when it ended, if known. A merge is final: an older delivery that comes late, or
    again, changes nothing, except to say when. Never raises."""
    try:
        if db_mgr is None:
            _note_in_memory(org_id, forge, repository, number, state, at)
            return
        row = OpenedPullRequestModel
        # Only what is news: another state, or when it reached the one it has.
        news = and_(row.state != "merged", row.state != state)
        if at is not None:
            news = or_(news, and_(row.state == state, row.closed_at.is_(None)))
        async with db_mgr.session(tenant_org_id=org_id) as session:
            await session.execute(
                update(row)
                .where(
                    row.org_id == org_id,
                    row.forge == forge,
                    func.lower(row.repository) == repository.lower(),
                    row.number == number,
                    news,
                )
                .values(state=state, closed_at=at)
            )
    except Exception as err:
        logger.warning("Could not note %s#%s as %s: %s", repository, number, state, err)


def _note_in_memory(
    org_id: str, forge: str, repository: str, number: int, state: str, at: int | None
) -> None:
    named = (org_id, forge, repository.lower(), number)
    for index, known in enumerate(_memory):
        if named != (known.org_id, known.forge, known.repository.lower(), known.number):
            continue
        if known.state not in ("merged", state) or (
            known.state == state and known.closed_at is None and at is not None
        ):
            _memory[index] = replace(known, state=state, closed_at=at)


async def recorded_since(db_mgr: Any, org_id: str) -> int:
    if db_mgr is None:
        return _memory_since
    async with db_mgr.session(tenant_org_id=org_id) as session:
        since = await session.scalar(
            select(OrganizationModel.results_since).where(OrganizationModel.id == org_id)
        )
    return int(since or 0)


@dataclass(frozen=True)
class PullRequestResult:
    """A pull request with the name of what it is counted under, and its share of the cost."""

    opened: OpenedPullRequest
    mission: tuple[str, str]
    agent: tuple[str, str]
    team: tuple[str, str]
    cost_usd: float


async def results(
    db_mgr: Any, ledger: UsageLedger, missions: MissionStore, org_id: str, since: int
) -> list[PullRequestResult]:
    """The pull requests opened since ``since``, the latest first."""
    found = await _opened_since(db_mgr, org_id, since)
    costs = await _cost_shares(db_mgr, ledger, org_id, {pull.session_id for pull in found})
    known = {m.id: m for m in await missions.all_for(org_id) if m.scope != "user"}
    names = {key: mission.name for key, mission in known.items()}
    agents = await shared_agents(db_mgr, org_id)
    teams = {team.id: team.name for team in await list_teams(db_mgr, org_id)}
    return [
        PullRequestResult(
            pull,
            mission=_named(pull.mission_id, names, "No mission", "Personal or deleted missions"),
            agent=_named(pull.agent_id, agents, "No agent", "Personal or deleted agents"),
            team=_named(
                pull.team_id or team_of(known.get(pull.mission_id or "")),
                teams,
                "No team",
                "Deleted teams",
            ),
            cost_usd=costs.get(pull.session_id, 0.0),
        )
        for pull in found
    ]


def _named(key: str | None, names: Mapping[str, str], none: str, other: str) -> tuple[str, str]:
    if not key:
        return NONE, none
    return (key, names[key]) if key in names else (OTHER, other)


async def _opened_since(db_mgr: Any, org_id: str, since: int) -> list[OpenedPullRequest]:
    if db_mgr is None:
        mine = [p for p in _memory if p.org_id == org_id and p.opened_at >= since]
        return sorted(mine, key=lambda p: p.opened_at, reverse=True)
    row = OpenedPullRequestModel
    fields = [getattr(row, name) for name in OpenedPullRequest.__dataclass_fields__]
    async with db_mgr.session(tenant_org_id=org_id) as session:
        found = await session.execute(
            select(*fields)
            .where(row.org_id == org_id, row.opened_at >= since)
            .order_by(row.opened_at.desc(), row.id)
        )
        return [OpenedPullRequest(**one) for one in found.mappings()]


async def _cost_shares(
    db_mgr: Any, ledger: UsageLedger, org_id: str, sessions: set[str]
) -> dict[str, float]:
    """What each pull request of a session cost: the session's spend, over all it ever opened."""
    counted: dict[str, int] = {}
    if db_mgr is None:
        for pull in _memory:
            if pull.org_id == org_id:
                counted[pull.session_id] = counted.get(pull.session_id, 0) + 1
    elif sessions:
        row = OpenedPullRequestModel
        async with db_mgr.session(tenant_org_id=org_id) as session:
            rows = await session.execute(
                select(row.session_id, func.count())
                .where(
                    row.org_id == org_id,
                    row.session_id == any_(literal(sorted(sessions), ARRAY(String))),
                )
                .group_by(row.session_id)
            )
            counted = {session_id: number for session_id, number in rows}
    spent = await ledger.cost_by_session(org_id, sorted(sessions))
    return {key: cost / max(counted.get(key, 1), 1) for key, cost in spent.items()}


def summed(found: Sequence[PullRequestResult]) -> dict[str, Any]:
    """Counts, rates and costs. What cannot be known yet (no pull request ended, none merged) is
    ``None``."""
    states = [one.opened.state for one in found]
    merged, closed = states.count("merged"), states.count("closed")
    cost = sum(one.cost_usd for one in found)
    hours = [
        (one.opened.closed_at - one.opened.opened_at) / 3600
        for one in found
        if one.opened.state == "merged" and one.opened.closed_at is not None
    ]
    return {
        "opened": len(found),
        "merged": merged,
        "closed": closed,
        "still_open": len(found) - merged - closed,
        "merge_rate": merged / (merged + closed) if merged + closed else None,
        "cost_usd": cost,
        "cost_per_merged_usd": cost / merged if merged else None,
        "median_hours_to_merge": max(median(hours), 0.0) if hours else None,
    }


def grouped(
    found: Sequence[PullRequestResult], of: Callable[[PullRequestResult], tuple[str, str]]
) -> list[dict[str, Any]]:
    """One line per mission, agent or team, by name: this compares work, it ranks nobody."""
    groups: dict[tuple[str, str], list[PullRequestResult]] = {}
    for one in found:
        groups.setdefault(of(one), []).append(one)
    lines = [
        {"key": key, "name": name, **summed(members)} for (key, name), members in groups.items()
    ]
    return sorted(lines, key=lambda g: (g["key"] in (NONE, OTHER), g["name"].lower(), g["key"]))
