"""What the agent's work became: its pull requests, merged or not, and what they cost."""

from __future__ import annotations

import csv
import io
import time
from datetime import UTC, datetime

from fastapi import APIRouter, Query, Request, Response
from pydantic import BaseModel, Field

from api.auth.access import _require_admin
from api.routers.usage import _usage_ledger
from api.services.mission_delivery import mission_store
from api.services.pull_request_results import (
    PullRequestResult,
    grouped,
    recorded_since,
    results,
    summed,
)

router = APIRouter(prefix="/v1/admin/results", tags=["Sessions & Telemetry"])

_DAY = 86_400
_CSV_COLUMNS = (
    "opened_at", "ended_at", "state", "forge", "repository", "number", "url",
    "mission", "agent", "team", "cost_usd",
)  # fmt: skip


class PullRequestTotals(BaseModel):
    opened: int
    merged: int
    closed: int = Field(..., description="Closed without merging")
    still_open: int
    merge_rate: float | None = Field(
        ..., description="Merged out of those that ended (0 to 1); null while none ended"
    )
    cost_usd: float = Field(..., description="What the conversations that opened them cost")
    cost_per_merged_usd: float | None = Field(
        ..., description="`cost_usd` over the merged ones; null while none is merged"
    )
    median_hours_to_merge: float | None


class ResultGroup(PullRequestTotals):
    key: str = Field(
        ..., description="An id, `none`, or `other` for members' own and deleted ones together"
    )
    name: str


class PullRequestResults(BaseModel):
    since: int = Field(..., description="Pull requests opened from this time on are counted")
    recorded_since: int = Field(
        ..., description="Nothing is known of pull requests opened before this time"
    )
    total: PullRequestTotals
    by_mission: list[ResultGroup]
    by_agent: list[ResultGroup]
    by_team: list[ResultGroup]


Days = Query(default=90, ge=1, le=3660, description="How many days back")


async def _found(request: Request, days: int) -> tuple[int, int, list[PullRequestResult]]:
    org_id, _, _ = _require_admin(request)
    db_mgr = getattr(request.app.state, "db_manager", None)
    recorded = await recorded_since(db_mgr, org_id)
    since = max(int(time.time()) - days * _DAY, recorded)
    missions = mission_store(request.app)
    found = await results(db_mgr, _usage_ledger(request), missions, org_id, since)
    return since, recorded, found


@router.get("", response_model=PullRequestResults)
async def get_pull_request_results(request: Request, days: int = Days) -> PullRequestResults:
    """The pull requests the agent opened (administrators): how many were merged, and what they
    cost, by mission, agent and team."""
    since, recorded, found = await _found(request, days)
    return PullRequestResults(
        since=since,
        recorded_since=recorded,
        total=PullRequestTotals(**summed(found)),
        by_mission=[ResultGroup(**g) for g in grouped(found, lambda one: one.mission)],
        by_agent=[ResultGroup(**g) for g in grouped(found, lambda one: one.agent)],
        by_team=[ResultGroup(**g) for g in grouped(found, lambda one: one.team)],
    )


@router.get("/pull-requests.csv", response_class=Response)
async def export_pull_request_results(request: Request, days: int = Days) -> Response:
    """The same pull requests as a CSV file, one line each (administrators)."""
    _, _, found = await _found(request, days)
    text = io.StringIO()
    writer = csv.writer(text)
    writer.writerow(_CSV_COLUMNS)
    writer.writerows([_cell(value) for value in _line(one)] for one in found)
    return Response(
        text.getvalue(),
        media_type="text/csv",
        headers={"Content-Disposition": 'attachment; filename="pull-requests.csv"'},
    )


def _line(one: PullRequestResult) -> tuple[str | int, ...]:
    pull = one.opened
    return (
        _moment(pull.opened_at), _moment(pull.closed_at), pull.state, pull.forge, pull.repository,
        pull.number, pull.url, one.mission[1], one.agent[1], one.team[1], f"{one.cost_usd:.4f}",
    )  # fmt: skip


def _moment(at: int | None) -> str:
    return datetime.fromtimestamp(at, tz=UTC).isoformat() if at is not None else ""


def _cell(value: str | int) -> str | int:
    """A name that starts like a formula would run as one in a spreadsheet."""
    if isinstance(value, str) and value.lstrip().startswith(("=", "+", "-", "@")):
        return f"'{value}"
    return value
