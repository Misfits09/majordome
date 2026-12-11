"""A member's own Slack account, connected through the Slack app's OAuth ("Sign in with Slack").

Connecting proves who the member is in Slack (it replaces pairing codes) and stores a user token
with read scopes, sealed like every member credential. A session only its owner sees reads Slack
with that token, so Slack itself decides what it may see: exactly what the member can.

The flow keeps nothing in a process, so any replica finishes it: the state is a signed token
naming the member, the organization and the bot whose app they approve, and a second signed token
in an HttpOnly cookie binds it to the browser that started it.
"""

from __future__ import annotations

import logging
import secrets
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlencode

from slack_sdk.errors import SlackApiError
from slack_sdk.web.async_client import AsyncWebClient

from api.auth import oauth_state
from api.services.audit import AuditService
from api.services.credentials import (
    delete_user_credential,
    get_user_credential,
    store_user_credential,
)
from api.services.slack_bots import OAuthClient, SlackBotRecord, SlackBotStore
from api.services.slack_link import (
    adopt_guest_sessions,
    link_member,
    linked_slack_user,
    slack_guest_of,
    unlink_member,
    workspace_org,
)
from specifications.interfaces.session import SessionRecord

logger = logging.getLogger(__name__)

SLACK_CONNECT_COOKIE = "majordome_slack_connect"
SLACK_CREDENTIAL = "slack"
SLACK_TIMEOUT_SECONDS = 10
AUTHORIZE_URL = "https://slack.com/oauth/v2/authorize"
_PURPOSE = "slack_connect"
# Reads only, and no direct messages: what a session of the member's reads as them. Posting stays
# with the bot, so nothing ever appears in Slack as written by the member.
USER_SCOPES = (
    "channels:history",
    "channels:read",
    "files:read",
    "groups:history",
    "groups:read",
    "search:read",
    "users:read",
)


class SlackConnectError(ValueError):
    """The connection could not be made; the message says why, to the member."""


@dataclass(frozen=True)
class ConnectStart:
    url: str
    cookie_value: str


@dataclass(frozen=True)
class SlackGrant:
    """What Slack issued for an approved connection."""

    slack_user_id: str
    team_id: str
    token: str
    scopes: tuple[str, ...]


@dataclass(frozen=True)
class SlackConnection:
    """A member's connected Slack account, without its token."""

    slack_user_id: str
    team_id: str
    scopes: tuple[str, ...]
    bot_id: str
    connected_at: int


async def connect_bot(store: SlackBotStore, org_id: str) -> tuple[SlackBotRecord, OAuthClient]:
    """The bot whose Slack app members connect through: the oldest enabled one with a client."""
    for record in await store.list(org_id):
        client = await store.oauth_client(org_id, record.id) if record.enabled else None
        if client is not None and record.team_id:
            return record, client
    raise SlackConnectError(
        "Connecting Slack accounts is not set up: an administrator adds the Slack app's client "
        "ID and secret to a bot in Settings > Slack."
    )


def start_connect(
    *,
    org_id: str,
    user_id: str,
    bot: SlackBotRecord,
    client_id: str,
    redirect_uri: str,
    return_to: str,
) -> ConnectStart:
    """Slack's approval page for the member, and the cookie that must come back with it."""
    nonce = secrets.token_urlsafe(16)
    state = oauth_state.sign(
        {
            "purpose": _PURPOSE,
            "org_id": org_id,
            "user_id": user_id,
            "bot_id": bot.id,
            "return_to": return_to,
            # Makes each start's state unique, so only the browser holding its cookie finishes it.
            "nonce": nonce,
        }
    )
    query = urlencode(
        {
            "client_id": client_id,
            "user_scope": ",".join(USER_SCOPES),
            "redirect_uri": redirect_uri,
            "state": state,
            # Opens the workspace the bot is in, not whichever one the browser used last.
            "team": bot.team_id or "",
        }
    )
    return ConnectStart(
        url=f"{AUTHORIZE_URL}?{query}",
        cookie_value=oauth_state.sign({"state": state, "nonce": nonce}),
    )


def take_connect(state: str, cookie_value: str | None) -> dict[str, Any]:
    """The flow's claims, when the state is genuine and this browser started it."""
    try:
        claims = oauth_state.verify(state)
        flow = oauth_state.verify(cookie_value or "")
    except ValueError as err:
        raise SlackConnectError("This connection expired or was not started here.") from err
    if (
        claims.get("purpose") != _PURPOSE
        or flow.get("state") != state
        or flow.get("nonce") != claims.get("nonce")
    ):
        raise SlackConnectError("This connection was started in another browser.")
    return claims


async def exchange_code(client: OAuthClient, code: str, redirect_uri: str) -> SlackGrant:
    """The member's user token for an approved connection."""
    try:
        response = await AsyncWebClient(timeout=SLACK_TIMEOUT_SECONDS).oauth_v2_access(
            client_id=client.client_id,
            client_secret=client.client_secret,
            code=code,
            redirect_uri=redirect_uri,
        )
    except SlackApiError as err:
        raise SlackConnectError(
            f"Slack refused the connection: {err.response.get('error')}"
        ) from err
    except Exception as err:
        logger.warning("Slack OAuth exchange failed: %s", type(err).__name__)
        raise SlackConnectError("Slack could not be reached to finish the connection.") from err
    authed: dict[str, Any] = response.get("authed_user") or {}
    team: dict[str, Any] = response.get("team") or {}
    token = str(authed.get("access_token") or "")
    if not token or not authed.get("id"):
        raise SlackConnectError("Slack did not issue an account token.")
    scopes = tuple(s for s in str(authed.get("scope") or "").split(",") if s)
    return SlackGrant(str(authed["id"]), str(team.get("id") or ""), token, scopes)


async def save_connection(
    db_mgr: Any, org_id: str, member_id: str, bot: SlackBotRecord, grant: SlackGrant
) -> int:
    """Link the member to their Slack user and keep the token; returns the sessions adopted.

    The workspace must be the bot's and belong to this organization, and a member already linked
    to another Slack user must disconnect first.
    """
    if not grant.team_id or grant.team_id != bot.team_id:
        raise SlackConnectError("Connect the account of the workspace the bot is in.")
    if await workspace_org(db_mgr, grant.team_id) not in (None, org_id):
        raise SlackConnectError("This Slack workspace belongs to another organization.")
    if db_mgr is None or not getattr(db_mgr, "session_factory", None):
        raise SlackConnectError("Connecting accounts needs the PostgreSQL store.")
    already = await linked_slack_user(db_mgr, org_id, member_id)
    if already and already != grant.slack_user_id:
        raise SlackConnectError(
            "Your account is linked to another Slack user: disconnect it first."
        )
    if not await link_member(db_mgr, member_id, org_id, grant.slack_user_id):
        raise SlackConnectError("Your account is not a member of this organization.")
    await store_user_credential(
        db_mgr,
        member_id,
        org_id,
        SLACK_CREDENTIAL,
        grant.token,
        {
            "slack_user_id": grant.slack_user_id,
            "team_id": grant.team_id,
            "scopes": list(grant.scopes),
            "bot_id": bot.id,
        },
    )
    adopted = await adopt_guest_sessions(
        db_mgr, org_id, grant.team_id, grant.slack_user_id, member_id
    )
    await AuditService(db_mgr).record(
        "credential_change",
        org_id=org_id,
        actor_user_id=member_id,
        result_summary="connected Slack account",
        metadata={
            "provider": SLACK_CREDENTIAL,
            "slack_user_id": grant.slack_user_id,
            "sessions_adopted": adopted,
        },
    )
    return adopted


async def connection_of(db_mgr: Any, org_id: str, member_id: str) -> SlackConnection | None:
    stored = await get_user_credential(db_mgr, member_id, SLACK_CREDENTIAL, org_id)
    if stored is None:
        return None
    meta = stored.metadata
    return SlackConnection(
        slack_user_id=str(meta.get("slack_user_id") or ""),
        team_id=str(meta.get("team_id") or ""),
        scopes=tuple(str(s) for s in meta.get("scopes") or []),
        bot_id=str(meta.get("bot_id") or ""),
        connected_at=stored.updated_at,
    )


async def member_slack_token(db_mgr: Any, org_id: str, member_id: str) -> str | None:
    """The member's Slack user token, for the platform's own calls during their turn.

    Read at each call, so a disconnection takes effect at the next one."""
    stored = await get_user_credential(db_mgr, member_id, SLACK_CREDENTIAL, org_id)
    return stored.secret if stored is not None else None


async def disconnect(db_mgr: Any, org_id: str, member_id: str) -> bool:
    """Revoke and forget the member's token, and unlink their Slack user."""
    token = await member_slack_token(db_mgr, org_id, member_id)
    if token:
        try:
            await AsyncWebClient(token=token, timeout=SLACK_TIMEOUT_SECONDS).auth_revoke()
        except Exception as err:  # revoked already, or Slack unreachable: forget it anyway
            logger.info("Slack token revocation skipped: %s", type(err).__name__)
    removed = await delete_user_credential(db_mgr, member_id, SLACK_CREDENTIAL, org_id)
    unlinked = await unlink_member(db_mgr, member_id, org_id)
    if removed or unlinked:
        await AuditService(db_mgr).record(
            "credential_change",
            org_id=org_id,
            actor_user_id=member_id,
            result_summary="disconnected Slack account",
            metadata={"provider": SLACK_CREDENTIAL},
        )
    return removed or unlinked


async def slack_owner_of(
    db_mgr: Any, org_id: str, record: SessionRecord, caller_id: str
) -> str | None:
    """The Slack user whose guest owns a direct-message session the caller does not own.

    Such a conversation is not made public: the caller opens it by connecting their Slack
    account, which adopts it only when they are that Slack user.
    """
    metadata = record.metadata if isinstance(record.metadata, dict) else {}
    if record.tenant_user_id == caller_id or not metadata.get("slack_is_dm"):
        return None
    guest = await slack_guest_of(db_mgr, org_id, record.tenant_user_id)
    return guest[1] if guest is not None else None
