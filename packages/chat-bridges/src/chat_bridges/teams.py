"""Microsoft Teams: Bot Framework activities in (a signed JWT on each request), Bot Connector
replies out.

Every inbound request is checked before it is read: an RS256 token from the Bot Framework's
published keys, for this bot's app id, from the Bot Framework issuer. Replies go only to a
``serviceUrl`` on Microsoft's Bot Framework hosts, so a request cannot point the platform's
credentialed calls elsewhere. Configured by ``TEAMS_APP_ID``, ``TEAMS_APP_PASSWORD`` and, for a
single-tenant bot (the only kind Azure still creates with a secret), ``TEAMS_TENANT_ID``; a
message of another tenant is refused (``TEAMS_ALLOWED_TENANT_IDS`` lists more).
"""

from __future__ import annotations

import logging
import time
from typing import Any
from urllib.parse import urlparse

import httpx
import jwt

from chat_bridges.retry import send
from specifications.interfaces.chat import IncomingChatMessage, ThreadMessage

logger = logging.getLogger(__name__)

REQUEST_TIMEOUT_SECONDS = 15.0
OPENID_CONFIG = "https://login.botframework.com/v1/.well-known/openidconfiguration"
ISSUER = "https://api.botframework.com"
TOKEN_URL = "https://login.microsoftonline.com/{tenant}/oauth2/v2.0/token"
# Where a multi-tenant bot, created before Azure stopped offering them, gets its token.
MULTI_TENANT = "botframework.com"
TOKEN_SCOPE = "https://api.botframework.com/.default"
# Teams accepts about 28 KB per message; kept well below it.
MAX_MESSAGE_CHARS = 12_000
_SERVICE_HOSTS = (".botframework.com", ".trafficmanager.net", ".teams.microsoft.com")
KEYS_TTL_SECONDS = 24 * 3600
# How often an unknown key id (a rotation, or a made-up token) may fetch the keys again.
KEYS_MIN_REFRESH_SECONDS = 300
# In ``TEAMS_ALLOWED_TENANT_IDS``: whoever installed the bot, from any Microsoft tenant.
ANY_TENANT = "*"


class TeamsAuthError(ValueError):
    """An inbound activity whose token is missing or not the Bot Framework's for this bot."""


def service_url_allowed(url: str) -> bool:
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    return parsed.scheme == "https" and any(host.endswith(suffix) for suffix in _SERVICE_HOSTS)


class TeamsPlatform:
    name = "teams"
    max_message_chars = MAX_MESSAGE_CHARS
    thread_note = ""

    def __init__(
        self,
        app_id: str,
        app_password: str,
        client: httpx.AsyncClient | None = None,
        *,
        tenant_id: str = "",
        allowed_tenants: frozenset[str] = frozenset(),
    ) -> None:
        self.app_id = app_id
        # The tenants the bot works for: the listed ones, else its own. A multi-tenant bot
        # without a list knows none: only linked members may ask it.
        listed = allowed_tenants or frozenset({tenant_id} if tenant_id else ())
        self._any_tenant = ANY_TENANT in listed
        self._tenants = frozenset(t.lower() for t in listed if t != ANY_TENANT)
        if any("." in tenant for tenant in self._tenants):
            logger.warning(
                "Teams messages carry the tenant's ID, not its domain name: give the ID in "
                "TEAMS_ALLOWED_TENANT_IDS, or every message is refused"
            )
        self._password = app_password
        self._token_url = TOKEN_URL.format(tenant=tenant_id or MULTI_TENANT)
        self._client = client or httpx.AsyncClient(timeout=REQUEST_TIMEOUT_SECONDS)
        self._token: tuple[str, float] = ("", 0.0)
        self._keys: tuple[jwt.PyJWKSet | None, float] = (None, 0.0)
        # conversation id -> the service URL its activities came from (where replies go).
        self._service_urls: dict[str, str] = {}

    # -- inbound -------------------------------------------------------------------------------

    async def _key_set(self, *, unknown_key: bool = False) -> jwt.PyJWKSet:
        keys, fetched = self._keys
        max_age = KEYS_MIN_REFRESH_SECONDS if unknown_key else KEYS_TTL_SECONDS
        if keys is None or time.time() - fetched > max_age:
            # Noted before the fetch, so a burst of unknown keys fetches once.
            self._keys = (keys, time.time())
            config = (await self._client.get(OPENID_CONFIG)).raise_for_status().json()
            document = (await self._client.get(str(config["jwks_uri"]))).raise_for_status().json()
            keys = jwt.PyJWKSet.from_dict(document)
            self._keys = (keys, time.time())
        return keys

    async def _signing_key(self, key_id: str | None) -> jwt.PyJWK:
        for unknown_key in (False, True):
            for key in (await self._key_set(unknown_key=unknown_key)).keys:
                if key.key_id == key_id:
                    return key
        raise TeamsAuthError("Invalid Bot Framework token: unknown signing key")

    async def verify(self, authorization: str | None) -> dict[str, Any]:
        """The token's claims, or ``TeamsAuthError``."""
        if not authorization or not authorization.startswith("Bearer "):
            raise TeamsAuthError("Missing bearer token")
        token = authorization.removeprefix("Bearer ")
        try:
            key = await self._signing_key(jwt.get_unverified_header(token).get("kid"))
            claims: dict[str, Any] = jwt.decode(
                token, key.key, algorithms=["RS256"], audience=self.app_id, issuer=ISSUER
            )
        except jwt.PyJWTError as err:
            raise TeamsAuthError(f"Invalid Bot Framework token: {err}") from err
        return claims

    def check_origin(self, claims: dict[str, Any], activity: dict[str, Any]) -> None:
        """The token was issued for the service the activity says replies go to."""
        claimed = str(claims.get("serviceurl") or "").rstrip("/").lower()
        if not claimed or claimed != str(activity.get("serviceUrl") or "").rstrip("/").lower():
            raise TeamsAuthError("The token was not issued for this activity's service URL")

    def message_of(self, activity: dict[str, Any]) -> IncomingChatMessage | None:
        """The message an activity addresses to the bot (Teams only sends those), or None."""
        if activity.get("type") != "message" or not service_url_allowed(
            str(activity.get("serviceUrl") or "")
        ):
            return None
        conversation = activity.get("conversation") or {}
        conversation_id = str(conversation.get("id") or "")
        tenant_id = str(
            conversation.get("tenantId")
            or (activity.get("channelData") or {}).get("tenant", {}).get("id")
            or ""
        )
        if self._tenants and not self._any_tenant and tenant_id.lower() not in self._tenants:
            logger.warning(
                "Refused a Teams message of tenant %r: not one the bot works for", tenant_id[:64]
            )
            return None
        self._service_urls[conversation_id] = str(activity["serviceUrl"]).rstrip("/")
        sender = activity.get("from") or {}
        text = _without_mentions(str(activity.get("text") or ""), activity)
        return IncomingChatMessage(
            platform=self.name,
            conversation_id=conversation_id,
            thread_id=str(activity.get("replyToId") or activity.get("id") or ""),
            message_id=str(activity.get("id") or ""),
            user_id=str(sender.get("aadObjectId") or sender.get("id") or ""),
            user_name=str(sender.get("name") or "someone"),
            text=text,
            tenant_id=tenant_id,
            direct=conversation.get("conversationType") == "personal",
            threadless=conversation.get("conversationType") in ("personal", "groupChat"),
            files=_files(activity),
        )

    # -- outbound ------------------------------------------------------------------------------

    async def _bearer(self) -> str:
        token, expires = self._token
        if token and time.time() < expires - 60:
            return token
        form = {
            "grant_type": "client_credentials",
            "client_id": self.app_id,
            "client_secret": self._password,
            "scope": TOKEN_SCOPE,
        }
        response = await send(lambda: self._client.post(self._token_url, data=form))
        body = response.raise_for_status().json()
        self._token = (
            str(body["access_token"]),
            time.time() + float(body.get("expires_in") or 3600),
        )
        return self._token[0]

    def _service(self, conversation_id: str) -> str:
        url = self._service_urls.get(conversation_id)
        if not url:
            raise TeamsAuthError(
                "No activity of this conversation was received; nothing to reply to"
            )
        return url

    def address_of(self, conversation_id: str) -> str:
        return self._service_urls.get(conversation_id, "")

    def restore_address(self, conversation_id: str, address: str) -> None:
        if service_url_allowed(address):
            self._service_urls.setdefault(conversation_id, address)

    def admits_guest(self, message: IncomingChatMessage) -> bool:
        # Another tenant's messages were refused already (``message_of``).
        return self._any_tenant or bool(self._tenants)

    async def is_public(self, conversation_id: str) -> bool:
        # A team's channel is read by its members, not by the whole organization.
        return False

    async def reply(self, conversation_id: str, thread_id: str, text: str) -> str:
        url = f"{self._service(conversation_id)}/v3/conversations/{conversation_id}/activities/{thread_id}"
        body = {"type": "message", "text": text, "textFormat": "markdown", "replyToId": thread_id}
        headers = {"Authorization": f"Bearer {await self._bearer()}"}
        made = await send(lambda: self._client.post(url, json=body, headers=headers))
        return str(made.raise_for_status().json().get("id") or "")

    async def thread_before(self, message: IncomingChatMessage) -> list[ThreadMessage]:
        # The Bot Connector gives a bot no history (that takes Microsoft Graph and its consent).
        return []

    def permalink(self, message: IncomingChatMessage) -> str | None:
        # A Teams deep link needs the team and channel ids of a channel message, which a
        # personal chat lacks: the thread is opened from Teams itself.
        return None

    async def edit(self, conversation_id: str, message_id: str, text: str) -> None:
        url = f"{self._service(conversation_id)}/v3/conversations/{conversation_id}/activities/{message_id}"
        body = {"type": "message", "text": text, "textFormat": "markdown"}
        headers = {"Authorization": f"Bearer {await self._bearer()}"}
        (await send(lambda: self._client.put(url, json=body, headers=headers))).raise_for_status()


def _files(activity: dict[str, Any]) -> int:
    """How many files came with the activity: Teams also attaches the text itself, as HTML."""
    return sum(
        not str(a.get("contentType") or "").startswith("text/html")
        for a in activity.get("attachments") or []
    )


def _without_mentions(text: str, activity: dict[str, Any]) -> str:
    """The text without the ``<at>Bot</at>`` mention Teams puts in channel messages."""
    for entity in activity.get("entities") or []:
        if entity.get("type") == "mention":
            mentioned = str(entity.get("text") or "")
            if mentioned:
                text = text.replace(mentioned, "")
    return text.strip()
