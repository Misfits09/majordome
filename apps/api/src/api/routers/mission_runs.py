"""A mission's runs: starting one (*Run now*, the mission's own webhook), reading, cancelling and
running it again.

``POST /v1/webhooks/missions/{org}/{id}`` is the mission's own inbound webhook, only for a mission
with a ``webhook`` trigger, whose access policy says who may call it (``mission_calls``). The
organization is in the path (it is not a secret) so the mission is read under its row-level
security, like any tenant's row.

Whoever sees a mission reads its runs, whoever manages it starts, cancels and repeats them. The
member who asked for a run reads and cancels that one, even of a mission they cannot see: a
webhook may be open to members its mission is not shared with.
"""

from __future__ import annotations

import json
from typing import Annotated, Any

from fastapi import APIRouter, Header, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from api.db.session import current_tenant_org_id
from api.routers.missions import managed_mission
from api.services.mission_calls import Call, access_of, authorise, claim, settle_claim
from api.services.mission_control import cancel_run, run_again, start_with
from api.services.mission_credentials import seal_given
from api.services.mission_delayed import DelayedRun, new_run_id
from api.services.mission_delays import delayed_run_store
from api.services.mission_delivery import mission_store
from api.services.mission_records import RunStore
from api.services.mission_runs import RunOutcome
from api.services.missions import MissionError
from api.services.ownership import manageable, request_viewer, visible
from api.services.run_credentials import Sealed
from specifications.interfaces.automation import (
    LIVE_SOURCE,
    Mission,
    MissionRun,
    MissionRunStatus,
    TriggerAccess,
    TriggerEvent,
)

router = APIRouter(prefix="/v1", tags=["Missions"])

MAX_INBOUND_BODY_BYTES = 64_000


# {MCP server id or name: {header or variable: value}}
Credentials = dict[str, dict[str, str]]


class RerunBody(BaseModel):
    credentials: Credentials = Field(
        default_factory=dict,
        description="What the mission's `caller_servers` need, by MCP server (id or name) then "
        "header or variable. Sealed, used by this run alone and deleted as it ends",
    )


class RunBody(RerunBody):
    text: str = Field(default="", max_length=8000, description="What this run is about")


class CalledWith(BaseModel):
    """The body of a call to a mission with `caller_servers`."""

    model_config = ConfigDict(extra="forbid")

    input: Any = None
    credentials: Credentials = Field(default_factory=dict)


class RunResult(BaseModel):
    status: str
    session_id: str = ""
    run_id: str = ""
    reason: str = ""
    starts_at: int | None = Field(
        default=None, description="When a delayed run starts (status 'scheduled'), epoch seconds"
    )


class RunView(BaseModel):
    id: str
    session_id: str
    source: str
    title: str
    status: str
    deliveries: list[dict[str, str]]
    started_at: int
    finished_at: int | None
    caller_user_id: str = Field(default="", description="The member who asked for the run")
    error: str | None = Field(default=None, description="Why a failed run failed")
    error_kind: str | None = Field(
        default=None, description="What kind of failure (a turn error kind: harness_auth, ...)"
    )


class RunDetail(RunView):
    mission_id: str
    result: dict[str, Any] | None = Field(
        default=None, description="What a `caller` delivery handed back"
    )


# -- starting --------------------------------------------------------------------------------


@router.post("/missions/{mission_id}/run", response_model=RunResult)
async def run_mission_now(mission_id: str, body: RunBody, request: Request) -> RunResult:
    """Start a run now, without moving the schedule (``text``: what this run is about)."""
    _, viewer, mission = await managed_mission(request, mission_id)
    event = TriggerEvent(
        source="api",
        title=mission.name,
        body=body.text or f"Run of '{mission.name}' started by hand.",
        actor=viewer.user_id,
        caller_user_id=viewer.user_id,
        trusted=True,
    )
    sealed = await sealed_credentials(request, mission, body.credentials)
    # The built-in mission has no member of its own: started by hand, it runs as who started it.
    outcome = await start_with(
        request.app, mission, event, sealed, new_run_id(), fallback_owner=viewer.user_id
    )
    return _run_result(outcome)


async def sealed_credentials(request: Request, mission: Mission, given: Credentials) -> Sealed:
    try:
        return await seal_given(getattr(request.app.state, "db_manager", None), mission, given)
    except MissionError as err:
        raise HTTPException(status_code=422, detail=str(err)) from err


def _run_result(outcome: RunOutcome) -> RunResult:
    return RunResult(
        status=outcome.status,
        session_id=outcome.session_id,
        run_id=outcome.run_id,
        reason=outcome.reason,
        starts_at=outcome.starts_at,
    )


async def called_mission(
    request: Request, org_id: str, mission_id: str, source: str
) -> tuple[Mission, TriggerAccess, dict[str, str]]:
    """The mission an anonymous call names, its trigger's policy and its stored secrets."""
    store = mission_store(request.app)
    mission = await store.get(org_id, mission_id)
    access = access_of(mission, source) if mission is not None else None
    if mission is None or access is None:
        raise HTTPException(status_code=404, detail="Mission not found")
    return mission, access, await store.secrets(org_id, mission_id)


@router.post("/webhooks/missions/{org_id}/{mission_id}", response_model=RunResult)
@router.post("/webhooks/missions/{org_id}/{mission_id}/{url_secret}", response_model=RunResult)
async def inbound_webhook(
    org_id: str,
    mission_id: str,
    request: Request,
    url_secret: str = "",
    x_majordome_timestamp: str = Header(default="", alias="X-Majordome-Timestamp"),
    x_majordome_signature: str = Header(default="", alias="X-Majordome-Signature"),
    idempotency_key: str = Header(default="", alias="Idempotency-Key"),
) -> RunResult:
    """A mission's own webhook. Its trigger's access says how the caller proves itself: signed
    (``X-Majordome-Signature: sha256=<hex HMAC of "<timestamp>.<body>">`` with the mission's
    secret, and ``X-Majordome-Timestamp`` within five minutes), by the secret the address ends
    with, or by a member's API token (``Authorization: Bearer``). The JSON body is what the run is
    about (capped); a mission with ``caller_servers`` takes an object with ``input``
    and ``credentials`` (by server, then header or variable) instead, and only ``input`` reaches the agent. A call already taken (the same signature or ``Idempotency-Key``, for a day)
    answers ``duplicate``, with the run it started, and starts nothing; one whose run could not start is not taken, and can be sent again. A trigger with ``delay_minutes`` answers
    ``scheduled`` and starts the run once the delay is over; ``queued`` says that the run waits for
    another one of the mission to end."""
    raw = await request.body()
    if len(raw) > MAX_INBOUND_BODY_BYTES:
        raise HTTPException(status_code=413, detail="The body is over 64 KB.")
    call = Call(raw, url_secret, x_majordome_timestamp, x_majordome_signature, idempotency_key)
    token = current_tenant_org_id.set(org_id)
    try:
        mission, access, stored = await called_mission(request, org_id, mission_id, "webhook")
        caller = await authorise(request, mission, access, stored, call)
        if not mission.enabled:
            return RunResult(status="ignored", reason="The mission is switched off.")
        about, credentials = _read_call(mission, raw)
        text = json.dumps(about, indent=2)[:8000]
        # Before the call is taken: one refused for its credentials can be sent again.
        sealed = await sealed_credentials(request, mission, credentials)
        db_mgr = getattr(request.app.state, "db_manager", None)
        taken = await claim(db_mgr, mission, access, call, caller)
        if not taken.first:
            return RunResult(
                status="duplicate", run_id=taken.run_id, reason="This call was already taken."
            )
    finally:
        current_tenant_org_id.reset(token)
    event = TriggerEvent(
        source="webhook",
        title=mission.name,
        body=f"The mission's webhook was called with:\n```json\n{text}\n```",
        actor=caller.actor,
        caller_user_id=caller.user_id,
        trusted=True,
    )
    run_id = taken.run_id or new_run_id()
    kept = False
    try:
        outcome = await start_with(request.app, mission, event, sealed, run_id, delayed=True)
        kept = not outcome.refused
        return _run_result(outcome)
    finally:
        await settle_claim(db_mgr, mission, taken, kept)


def _read_call(mission: Mission, raw: bytes) -> tuple[Any, Credentials]:
    """(what the run is about, its credentials) from a webhook's body. No refusal quotes the body:
    it may hold a credential."""
    try:
        body = json.loads(raw or b"{}")
    except ValueError as err:
        raise HTTPException(status_code=422, detail="The body is not JSON.") from err
    if not mission.caller_servers:
        return body, {}
    try:
        call = CalledWith.model_validate(body)
    except ValidationError as err:
        raise HTTPException(
            status_code=422,
            detail='This mission takes {"input": ..., "credentials": {server: {name: value}}}.',
        ) from err
    return call.input, call.credentials


# -- reading, cancelling, repeating ----------------------------------------------------------


def _waiting_view(run: DelayedRun, mission: Mission) -> dict[str, Any]:
    return {
        "id": run.id, "session_id": "", "source": run.event.source,
        "title": run.event.title or mission.name,
        "status": "queued" if run.queued_at else "scheduled", "deliveries": [],
        "started_at": run.due_at, "finished_at": None,
        "caller_user_id": run.event.caller_user_id,
    }  # fmt: skip


def _view(run: MissionRun) -> dict[str, Any]:
    return {
        "id": run.id, "session_id": run.session_id, "source": run.source, "title": run.title,
        "status": run.status, "deliveries": [dict(d) for d in run.deliveries],
        "started_at": run.started_at, "finished_at": run.finished_at, "error": run.error,
        "error_kind": run.error_kind, "caller_user_id": run.caller_user_id,
    }  # fmt: skip


@router.get("/missions/{mission_id}/runs", response_model=list[RunView])
async def list_runs(
    mission_id: str,
    request: Request,
    before: Annotated[str, Query(max_length=64, description="Runs older than this one")] = "",
    status: Annotated[
        list[MissionRunStatus] | None, Query(description="Only runs in these statuses")
    ] = None,
) -> list[RunView]:
    """The mission's runs, newest first, 50 at a time, with how each delivery went. The first page
    starts with those still waiting: ``scheduled`` with the time they start, or ``queued`` until
    another run ends."""
    org_id, viewer = await request_viewer(request)
    mission = await mission_store(request.app).get(org_id, mission_id)
    if mission is None or not visible(mission, viewer):
        raise HTTPException(status_code=404, detail="Mission not found")
    waiting = [] if before else await delayed_run_store(request.app).of_mission(org_id, mission_id)
    first = [RunView(**_waiting_view(w, mission)) for w in reversed(waiting)]
    runs = await _run_store(request).of_mission(
        org_id, mission_id, before=before, statuses=status or ()
    )
    return [view for view in first if not status or view.status in status] + [
        RunView(**_view(r)) for r in runs
    ]


def _run_store(request: Request) -> RunStore:
    return RunStore(getattr(request.app.state, "db_manager", None))


async def _run_of(
    request: Request, mission_id: str, run_id: str
) -> tuple[Mission, RunDetail, bool]:
    """The run and whether the caller may act on it; 404 when they may not even read it."""
    org_id, viewer = await request_viewer(request)
    mission = await mission_store(request.app).get(org_id, mission_id)
    if mission is not None and (fields := await _find(request, mission, run_id)) is not None:
        detail = RunDetail(mission_id=mission.id, **fields)
        asked_for_it = detail.caller_user_id == viewer.user_id
        if visible(mission, viewer) or asked_for_it:
            return mission, detail, asked_for_it or manageable(mission, viewer)
    raise HTTPException(status_code=404, detail="Run not found")


async def _find(request: Request, mission: Mission, run_id: str) -> dict[str, Any] | None:
    waiting = await delayed_run_store(request.app).get(mission.org_id, run_id)
    if waiting is not None and waiting.mission_id == mission.id:
        return _waiting_view(waiting, mission)
    found = await _run_store(request).get(mission.org_id, run_id)
    if found is None or found[0].mission_id != mission.id:
        return None
    return {**_view(found[0]), "result": found[0].result}


@router.get("/missions/{mission_id}/runs/{run_id}", response_model=RunDetail)
async def get_run(mission_id: str, run_id: str, request: Request) -> RunDetail:
    """One run: where it stands, how each delivery went and the result of a `caller` delivery."""
    return (await _run_of(request, mission_id, run_id))[1]


@router.post("/missions/{mission_id}/runs/{run_id}/cancel", response_model=RunDetail)
async def cancel_mission_run(mission_id: str, run_id: str, request: Request) -> RunDetail:
    """Stop a run that waits or runs, for those who manage the mission and whoever asked for the
    run. Its session stays; nothing is delivered (a required check reports `failure`)."""
    mission, detail, may_act = await _run_of(request, mission_id, run_id)
    if not may_act:
        raise HTTPException(status_code=403, detail="You cannot cancel this run.")
    if not await cancel_run(request.app, mission, run_id, "The run was cancelled."):
        raise HTTPException(status_code=409, detail="The run is already over.")
    if detail.status in ("scheduled", "queued"):
        return detail.model_copy(update={"status": "cancelled"})
    return (await _run_of(request, mission_id, run_id))[1]


@router.post("/missions/{mission_id}/runs/{run_id}/rerun", response_model=RunResult)
async def rerun_mission_run(
    mission_id: str, run_id: str, request: Request, body: RerunBody | None = None
) -> RunResult:
    """Start a new run of what a finished run was about, with the mission as it is now. The
    credentials a caller gave are not kept: a mission that needs some is given them again."""
    _, viewer, mission = await managed_mission(request, mission_id)
    _, detail, _ = await _run_of(request, mission_id, run_id)
    if detail.status in ("running", "paused", "scheduled", "queued"):
        raise HTTPException(status_code=409, detail="The run is not over: cancel it first.")
    if detail.source == LIVE_SOURCE:
        raise HTTPException(status_code=409, detail="Only its caller can start a live run.")
    sealed = await sealed_credentials(request, mission, body.credentials if body else {})
    outcome = await run_again(request.app, mission, run_id, viewer.user_id, sealed)
    if outcome is None:
        raise HTTPException(status_code=409, detail="The run's event was not kept.")
    return _run_result(outcome)
