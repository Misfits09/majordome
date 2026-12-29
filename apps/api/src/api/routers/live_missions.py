"""Live mission runs: opening one, and the WebSocket its caller works with the agent over."""

from __future__ import annotations

import json
from typing import Any

import jsonschema
from fastapi import APIRouter, Header, HTTPException, Request, WebSocket
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from api.db.session import current_tenant_org_id
from api.routers.mission_runs import (
    MAX_INBOUND_BODY_BYTES,
    Credentials,
    called_mission,
    sealed_credentials,
)
from api.services.live.lifecycle import (
    TICKET_SECONDS,
    LiveError,
    never_started,
    open_run,
    renew_ticket,
)
from api.services.mission_calls import Call, authorise, claim, settle_claim
from api.services.mission_delayed import new_run_id
from api.sockets.live_socket import LiveSocket
from specifications.interfaces.automation import LIVE_SOURCE, TriggerEvent
from specifications.interfaces.live import (
    CALLER_TOOL_PREFIX,
    MAX_CALLER_TOOL_DESCRIPTION_CHARS,
    MAX_CALLER_TOOL_TIMEOUT_SECONDS,
    MAX_CALLER_TOOLS,
    MAX_CALLER_TOOLS_CHARS,
    CallerTool,
)

router = APIRouter(prefix="/v1/live", tags=["Missions"])

CONNECT_PATH = "/v1/live/connect"


class CallerToolBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # The model's tool names hold 64 characters, the prefix included.
    name: str = Field(pattern=r"^[A-Za-z0-9_-]{1,48}$", description="What the agent calls it")
    description: str = Field(
        min_length=1,
        max_length=MAX_CALLER_TOOL_DESCRIPTION_CHARS,
        description="When and how the agent should use it",
    )
    input_schema: dict[str, Any] = Field(
        default_factory=dict, description="JSON Schema of its arguments (an object)"
    )
    read_only: bool = Field(
        default=False, description="It changes nothing: allowed in plan mode too"
    )
    timeout_seconds: int = Field(
        default=0,
        ge=0,
        le=MAX_CALLER_TOOL_TIMEOUT_SECONDS,
        description="How long the agent waits for a result; 0: as long as the caller is there",
    )


class LiveCallBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    input: Any = Field(default=None, description="What the run is about")
    tools: list[CallerToolBody] = Field(
        default_factory=list,
        max_length=MAX_CALLER_TOOLS,
        description="The tools the caller runs for the agent",
    )
    credentials: Credentials = Field(
        default_factory=dict,
        description="What the mission's `caller_servers` need, by MCP server then header or "
        "variable",
    )


class OpenedRun(BaseModel):
    run_id: str
    ticket: str = Field(description="Starts the run, once: the first message on the WebSocket")
    connect_path: str = Field(description="The WebSocket to connect to")
    expires_in: int = Field(description="Seconds the ticket is valid for")


@router.post("/missions/{org_id}/{mission_id}", response_model=OpenedRun, status_code=201)
@router.post(
    "/missions/{org_id}/{mission_id}/{url_secret}", response_model=OpenedRun, status_code=201
)
async def open_live_run(
    org_id: str,
    mission_id: str,
    request: Request,
    url_secret: str = "",
    x_majordome_timestamp: str = Header(default="", alias="X-Majordome-Timestamp"),
    x_majordome_signature: str = Header(default="", alias="X-Majordome-Signature"),
    idempotency_key: str = Header(default="", alias="Idempotency-Key"),
) -> OpenedRun:
    """Open a live run of a mission with a ``live`` trigger. The caller proves itself as for the
    mission's webhook. The JSON body holds ``input`` (what the run is about), ``tools`` (what the
    caller runs for the agent) and ``credentials``. The run starts when the caller connects the
    WebSocket ``connect_path`` and sends ``{"type": "start", "ticket": ...}``. A call already taken
    is refused with ``409``, unless its run has not started: the same ``Idempotency-Key`` then gets a
    new ticket for it."""
    raw = await request.body()
    if len(raw) > MAX_INBOUND_BODY_BYTES:
        raise HTTPException(status_code=413, detail="The body is over 64 KB.")
    call = Call(raw, url_secret, x_majordome_timestamp, x_majordome_signature, idempotency_key)
    token = current_tenant_org_id.set(org_id)
    try:
        mission, access, stored = await called_mission(request, org_id, mission_id, LIVE_SOURCE)
        caller = await authorise(request, mission, access, stored, call)
        if not mission.enabled:
            raise HTTPException(status_code=409, detail="The mission is switched off.")
        body = _read(raw)
        tools = _declared(body.tools)
        sealed = await sealed_credentials(request, mission, body.credentials)
        db_mgr = getattr(request.app.state, "db_manager", None)
        taken = await claim(db_mgr, mission, access, call, caller)
        if taken.again and (ticket := await renew_ticket(request.app, org_id, taken.run_id)):
            return _opened(taken.run_id, ticket)
        reopened = taken.again and await never_started(request.app, org_id, taken.run_id)
        if not (taken.first or reopened):
            raise HTTPException(status_code=409, detail="This call was already taken.")
        event = TriggerEvent(
            source=LIVE_SOURCE,
            title=mission.name,
            body=_about(body, tools),
            actor=caller.actor,
            caller_user_id=caller.user_id,
            trusted=True,
        )
        run_id = taken.run_id or new_run_id()
        options = next(t.live for t in mission.triggers if t.source == LIVE_SOURCE)
        kept = False
        try:
            ticket = await open_run(request.app, mission, options, event, tools, sealed, run_id)
            kept = True
        finally:
            await settle_claim(db_mgr, mission, taken, kept)
    except LiveError as err:
        raise HTTPException(status_code=429, detail=str(err)) from err
    finally:
        current_tenant_org_id.reset(token)
    return _opened(run_id, ticket)


def _opened(run_id: str, ticket: str) -> OpenedRun:
    return OpenedRun(
        run_id=run_id, ticket=ticket, connect_path=CONNECT_PATH, expires_in=TICKET_SECONDS
    )


def _read(raw: bytes) -> LiveCallBody:
    """The call; a refusal says where it is wrong, and never quotes it (it may hold a secret)."""
    try:
        return LiveCallBody.model_validate_json(raw or b"{}")
    except ValidationError as err:
        first = err.errors(include_input=False, include_url=False, include_context=False)[0]
        place = ".".join(str(part) for part in first["loc"]) or "the body"
        raise HTTPException(status_code=422, detail=f"{place}: {first['msg']}") from err


def _declared(bodies: list[CallerToolBody]) -> tuple[CallerTool, ...]:
    names = [body.name for body in bodies]
    if len(set(names)) != len(names):
        raise HTTPException(status_code=422, detail="Each tool has a name of its own.")
    if len(json.dumps([body.model_dump() for body in bodies])) > MAX_CALLER_TOOLS_CHARS:
        raise HTTPException(
            status_code=422,
            detail=f"The tools are limited to {MAX_CALLER_TOOLS_CHARS:,} characters together: "
            "every step of the run sends them to the model.",
        )
    for body in bodies:
        _check_schema(body)
    return tuple(CallerTool(**body.model_dump()) for body in bodies)


def _check_schema(body: CallerToolBody) -> None:
    schema = body.input_schema
    if schema and schema.get("type") != "object":
        raise HTTPException(
            status_code=422, detail=f"{body.name}: the input schema describes an object."
        )
    try:
        jsonschema.Draft202012Validator.check_schema(schema)
    except jsonschema.SchemaError as err:
        raise HTTPException(
            status_code=422, detail=f"{body.name}: not a valid JSON Schema: {err.message}"
        ) from err


def _about(body: LiveCallBody, tools: tuple[CallerTool, ...]) -> str:
    text = json.dumps(body.input, indent=2)[:8000]
    about = f"A program started this run and stays connected to it. It said:\n```json\n{text}\n```"
    if not tools:
        return about
    names = ", ".join(f"`{CALLER_TOOL_PREFIX}{tool.name}`" for tool in tools)
    return f"{about}\nIt runs these tools for you: {names}."


@router.websocket("/connect")
async def live_socket(websocket: WebSocket) -> None:
    """A live run's connection: its first message holds the ticket, or a resume token."""
    await LiveSocket(websocket).serve()
