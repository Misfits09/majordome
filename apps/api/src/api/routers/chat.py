"""The chat platforms besides Slack: Microsoft Teams' messaging endpoint, and the accounts a
member links on each."""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from chat_bridges.teams import TeamsAuthError, TeamsPlatform
from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field

from api.auth.access import _get_request_identity
from api.auth.roles import require_writer
from api.services import chat_links
from specifications.interfaces.chat import CHAT_LABELS

router = APIRouter(prefix="/v1/chat", tags=["Chat platforms"])
logger = logging.getLogger(__name__)
_background: set[asyncio.Task[None]] = set()


@router.post("/teams/messages", status_code=202)
async def teams_messages(request: Request) -> dict[str, Any]:
    """A Bot Framework activity: its token is checked, then it is answered in the background
    (Teams expects a reply within seconds; the answer arrives as messages in the thread)."""
    bridges = getattr(request.app.state, "chat_bridges", None)
    bridge = getattr(bridges, "teams", None)
    if bridge is None or not isinstance(bridge.platform, TeamsPlatform):
        raise HTTPException(status_code=404, detail="Microsoft Teams is not configured")
    try:
        claims = await bridge.platform.verify(request.headers.get("authorization"))
        activity = await request.json()
        bridge.platform.check_origin(claims, activity)
    except TeamsAuthError as err:
        raise HTTPException(status_code=401, detail=str(err)) from err
    message = bridge.platform.message_of(activity)
    if message is None:
        return {"status": "ignored"}
    task = asyncio.create_task(bridge.deliver(message))
    _background.add(task)
    task.add_done_callback(_background.discard)
    return {"status": "accepted"}


class ChatAccount(BaseModel):
    platform: str
    label: str
    linked: bool
    user_name: str = ""


class ChatAccounts(BaseModel):
    accounts: list[ChatAccount] = Field(
        description="One per chat platform that works for the caller's organization"
    )


class ChatLinkCode(BaseModel):
    code: str = Field(description="Shown once; send `connect <code>` to the bot directly")
    expires_at: int


def _platforms(request: Request, org_id: str) -> tuple[str, ...]:
    bridges = getattr(request.app.state, "chat_bridges", None)
    if bridges is None or bridges.org_id != org_id:
        return ()
    configured: tuple[str, ...] = bridges.configured()
    return configured


@router.get("/accounts", response_model=ChatAccounts)
async def chat_accounts(request: Request) -> ChatAccounts:
    """Who the signed-in member is on each chat platform the deployment connected."""
    org_id, user_id, _ = _get_request_identity(request)
    db_mgr = getattr(request.app.state, "db_manager", None)
    links = {k.platform: k for k in await chat_links.links_of_member(db_mgr, org_id, user_id)}
    return ChatAccounts(
        accounts=[
            ChatAccount(
                platform=name,
                label=CHAT_LABELS[name],
                linked=name in links,
                user_name=links[name].chat_user_name if name in links else "",
            )
            for name in _platforms(request, org_id)
        ]
    )


@router.post("/link-codes", response_model=ChatLinkCode)
async def make_link_code(request: Request) -> ChatLinkCode:
    """A one-time code (ten minutes) that links whoever sends it to the bot to the caller."""
    org_id, user_id, roles = _get_request_identity(request)
    require_writer(roles, "link a chat account")
    if not _platforms(request, org_id):
        raise HTTPException(status_code=409, detail="No chat platform works for this organization")
    db_mgr = getattr(request.app.state, "db_manager", None)
    code, expires_at = await chat_links.issue_code(db_mgr, org_id, user_id)
    return ChatLinkCode(code=code, expires_at=expires_at)


@router.delete("/accounts/{platform}")
async def unlink_chat_account(platform: str, request: Request) -> dict[str, bool]:
    """Forget who the signed-in member is on ``platform``."""
    org_id, user_id, roles = _get_request_identity(request)
    require_writer(roles, "unlink a chat account")
    db_mgr = getattr(request.app.state, "db_manager", None)
    return {"unlinked": await chat_links.unlink(db_mgr, org_id, user_id, platform)}
