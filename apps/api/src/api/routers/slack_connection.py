"""A member connecting their own Slack account, and opening the Slack conversations it owns."""

from __future__ import annotations

from urllib.parse import urlencode

from fastapi import APIRouter, HTTPException, Query, Request, Response
from fastapi.responses import RedirectResponse
from pydantic import BaseModel, Field

from api.auth.access import _get_request_identity
from api.auth.identity import is_production
from api.auth.origin import public_origin
from api.auth.roles import can_write
from api.services.slack_bots import SlackBotStore
from api.services.slack_connection import (
    SLACK_CONNECT_COOKIE,
    USER_SCOPES,
    SlackConnectError,
    connect_bot,
    connection_of,
    disconnect,
    exchange_code,
    save_connection,
    slack_owner_of,
    start_connect,
    take_connect,
)

router = APIRouter(prefix="/v1/slack", tags=["Slack"])
_COOKIE_PATH = "/v1/slack/connect"
_DEFAULT_RETURN = "/settings/slack"


class SlackConnectionStatus(BaseModel):
    available: bool = Field(description="An administrator set up connecting accounts on a bot")
    connected: bool
    slack_user_id: str | None = None
    team_id: str | None = None
    scopes: list[str] = Field(default_factory=list)
    missing_scopes: list[str] = Field(
        default_factory=list, description="Scopes the connection lacks: connect again to add them"
    )


class ConnectUrl(BaseModel):
    authorization_url: str


class SessionSlackOwner(BaseModel):
    connect_required: bool = Field(
        description="True when the session is a Slack direct message of a Slack user who has not "
        "connected an account: connecting it, as that user, is how its owner opens it."
    )
    slack_user_id: str | None = Field(default=None, description="That Slack user, when required")


def _store(request: Request) -> SlackBotStore:
    return getattr(request.app.state, "slack_bot_store", None) or SlackBotStore(
        getattr(request.app.state, "db_manager", None)
    )


def _redirect_uri(request: Request) -> str:
    return f"{public_origin(request)}/v1/slack/connect/callback"


def _safe_return(path: str | None) -> str:
    """A page of this site to come back to; anything else is the Slack settings page."""
    if not path or not path.startswith("/") or path.startswith("//") or "\\" in path:
        return _DEFAULT_RETURN
    return path[:512]


def _with_outcome(path: str, **outcome: str) -> str:
    return f"{path}{'&' if '?' in path else '?'}{urlencode(outcome)}"


@router.get("/connection", response_model=SlackConnectionStatus)
async def get_slack_connection(request: Request) -> SlackConnectionStatus:
    """Whether the signed-in member's Slack account is connected, and with which scopes."""
    org_id, user_id, _ = _get_request_identity(request)
    db_mgr = getattr(request.app.state, "db_manager", None)
    try:
        await connect_bot(_store(request), org_id)
        available = True
    except SlackConnectError:
        available = False
    found = await connection_of(db_mgr, org_id, user_id)
    if found is None:
        return SlackConnectionStatus(available=available, connected=False)
    return SlackConnectionStatus(
        available=available,
        connected=True,
        slack_user_id=found.slack_user_id,
        team_id=found.team_id,
        scopes=list(found.scopes),
        missing_scopes=[s for s in USER_SCOPES if s not in found.scopes],
    )


@router.post("/connect/start", response_model=ConnectUrl)
async def start_slack_connection(
    request: Request, response: Response, return_to: str | None = Query(None)
) -> ConnectUrl:
    """Slack's approval page for the member, and an HttpOnly cookie for the way back."""
    org_id, user_id, roles = _get_request_identity(request)
    if not can_write(roles):
        raise HTTPException(status_code=403, detail="Forbidden: read-only role cannot connect")
    try:
        bot, client = await connect_bot(_store(request), org_id)
    except SlackConnectError as err:
        raise HTTPException(status_code=409, detail=str(err)) from err
    started = start_connect(
        org_id=org_id,
        user_id=user_id,
        bot=bot,
        client_id=client.client_id,
        redirect_uri=_redirect_uri(request),
        return_to=_safe_return(return_to),
    )
    response.set_cookie(
        key=SLACK_CONNECT_COOKIE,
        value=started.cookie_value,
        max_age=600,
        httponly=True,
        secure=is_production(),
        samesite="lax",
        path=_COOKIE_PATH,
    )
    return ConnectUrl(authorization_url=started.url)


@router.get("/connect/callback")
async def finish_slack_connection(
    request: Request,
    state: str = Query(""),
    code: str = Query(""),
    error: str = Query(""),
) -> RedirectResponse:
    """Slack sends the browser back here: the code becomes the connection of the member who
    started it (checked against who is signed in now)."""
    org_id, user_id, _ = _get_request_identity(request)
    db_mgr = getattr(request.app.state, "db_manager", None)
    back = _DEFAULT_RETURN
    try:
        flow = take_connect(state, request.cookies.get(SLACK_CONNECT_COOKIE))
        back = _safe_return(str(flow.get("return_to") or ""))
        if (flow.get("org_id"), flow.get("user_id")) != (org_id, user_id):
            raise SlackConnectError("This connection belongs to someone else.")
        if error or not code:
            raise SlackConnectError("The connection was cancelled in Slack.")
        bot, client = await connect_bot(_store(request), org_id)
        if bot.id != flow.get("bot_id"):
            raise SlackConnectError("The Slack app changed meanwhile: connect again.")
        grant = await exchange_code(client, code, _redirect_uri(request))
        await save_connection(db_mgr, org_id, user_id, bot, grant)
    except SlackConnectError as err:
        return RedirectResponse(_with_outcome(back, slack="failed", reason=str(err)[:160]))
    done = RedirectResponse(_with_outcome(back, slack="connected"))
    done.delete_cookie(SLACK_CONNECT_COOKIE, path=_COOKIE_PATH)
    return done


@router.delete("/connection")
async def delete_slack_connection(request: Request) -> dict[str, bool]:
    """Revoke the member's Slack token and unlink their Slack user."""
    org_id, user_id, _ = _get_request_identity(request)
    removed = await disconnect(getattr(request.app.state, "db_manager", None), org_id, user_id)
    return {"disconnected": removed}


@router.get("/session-owner", response_model=SessionSlackOwner)
async def get_session_slack_owner(
    request: Request, session_id: str = Query(..., min_length=1, max_length=128)
) -> SessionSlackOwner:
    """Whether the signed-in member can open ``session_id`` by connecting its Slack owner."""
    org_id, user_id, _ = _get_request_identity(request)
    record = await request.app.state.session_store.get_session(session_id)
    if record is None or record.tenant_org_id != org_id:
        return SessionSlackOwner(connect_required=False)
    owner = await slack_owner_of(
        getattr(request.app.state, "db_manager", None), org_id, record, user_id
    )
    if owner is None:
        return SessionSlackOwner(connect_required=False)
    return SessionSlackOwner(connect_required=True, slack_user_id=owner)
