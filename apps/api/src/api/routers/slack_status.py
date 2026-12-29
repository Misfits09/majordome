"""Slack connection status and test, bot by bot."""

import logging
import time
from typing import Any

from fastapi import APIRouter, Request
from pydantic import BaseModel, Field

from api.auth.access import _get_request_identity
from api.auth.roles import is_admin
from api.services.slack_bot_status import BotState, shown_status
from api.services.slack_bots import SlackBotStore

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/v1", tags=["Sessions & Telemetry"])


class SlackBotConnection(BaseModel):
    """One bot's connection, as the server that holds it last reported."""

    id: str
    name: str
    handle: str | None = None
    team_id: str | None = None
    team_name: str | None = None
    bot_user_id: str | None = None
    state: BotState = Field(
        description="`offline`: no server has reported the bot in the last two minutes"
    )
    error: str = Field("", description="Why it is not connected (administrators only)")
    reported_at: int = Field(0, description="When it was last reported (0: never)")
    quota_counters: dict[str, int] = Field(
        default_factory=dict,
        description="Rate limit, quota and connection counters since the server started "
        "(administrators only)",
    )


class SlackStatusResponse(BaseModel):
    """The organization's Slack bots and whether they are connected."""

    is_configured: bool = Field(description="Whether an enabled bot has its tokens")
    is_connected: bool = Field(description="Whether every enabled bot is connected")
    status_message: str
    bots: list[SlackBotConnection] = Field(default_factory=list)


def _bot_store(request: Request) -> SlackBotStore:
    store = getattr(request.app.state, "slack_bot_store", None)
    if store is None:
        store = SlackBotStore(getattr(request.app.state, "db_manager", None))
        request.app.state.slack_bot_store = store
    return store


@router.get("/slack/status", response_model=SlackStatusResponse)
async def get_slack_status(request: Request) -> SlackStatusResponse:
    """The state of each of the organization's Slack bots, the same whichever server answers."""
    org_id, _, roles = _get_request_identity(request)
    admin = is_admin(roles)
    store = _bot_store(request)
    records, stored, now = await store.list(org_id), await store.statuses(org_id), time.time()
    bots = []
    for record in records:
        status = shown_status(record, stored.get(record.id), now)
        bots.append(
            SlackBotConnection(
                id=record.id,
                name=record.name,
                handle=record.handle,
                team_id=record.team_id,
                team_name=record.team_name,
                bot_user_id=record.bot_user_id,
                state=status.state,
                error=status.error if admin else "",
                reported_at=status.reported_at,
                quota_counters=status.counters if admin else {},
            )
        )
    enabled = [bot for bot in bots if bot.state != "disabled"]
    connected = sum(bot.state == "connected" for bot in enabled)
    return SlackStatusResponse(
        is_configured=any(r.enabled and r.bot_token_fingerprint for r in records),
        is_connected=bool(enabled) and connected == len(enabled),
        status_message=f"{connected} of {len(enabled)} Slack bots connected"
        if enabled
        else "No Slack bot is enabled for this organization",
        bots=bots,
    )


async def _answers(assistant: Any) -> tuple[bool, str]:
    """Whether Slack accepts one running bot's token, and what to say about it."""
    name = assistant.bot.name if assistant.bot is not None else "The bot"
    if await assistant.authenticate():
        return True, f"{name}: connected to '{assistant.team_name}' as @{assistant.bot_user_name}."
    return False, f"{name}: {assistant.connection_error}."


@router.post("/slack/test")
async def test_slack_socket_connection(request: Request) -> dict[str, Any]:
    """Ask Slack whether it accepts the token of each of the organization's running bots."""
    org_id, _, _ = _get_request_identity(request)
    manager = getattr(request.app.state, "slack_bot_manager", None)
    assistants = manager.for_org(org_id) if manager is not None else []
    if not assistants:
        return {
            "ok": False,
            "success": False,
            "message": "No Slack bot is running for this organization. Add one in Settings > Slack.",
        }
    answers = [await _answers(assistant) for assistant in assistants]
    ok = all(accepted for accepted, _ in answers)
    return {"ok": ok, "success": ok, "message": " ".join(text for _, text in answers)}
