"""Discord: a bot's gateway events in, REST replies out.

The bot answers direct messages and messages that mention it (a reply to one of its messages does).
It asks for no privileged intent: Discord only sends it the text of those. A mention in a channel
opens a thread on that message, whose id is the message's, so the thread a later message is in
names its session by itself. Configured by ``DISCORD_BOT_TOKEN``; ``DISCORD_GUILD_IDS`` lists the
servers whose people may ask without being linked (none by default: anyone can join a public one).
"""

from __future__ import annotations

import asyncio
import json
import logging
import random
import re
from collections.abc import Callable, Coroutine
from typing import Any

import httpx
import websockets

from chat_bridges.retry import send
from specifications.interfaces.chat import IncomingChatMessage, ThreadMessage

logger = logging.getLogger(__name__)

API_URL = "https://discord.com/api/v10"
REQUEST_TIMEOUT_SECONDS = 15.0
MAX_BACKOFF_SECONDS = 60.0
MAX_MESSAGE_CHARS = 2000
THREAD_NAME_CHARS = 80
# Messages that never opened a thread (a refused command) are forgotten past this.
MAX_TITLES = 1000
# Servers, messages in them, direct messages.
INTENTS = (1 << 0) | (1 << 9) | (1 << 12)
_DISPATCH, _HEARTBEAT, _IDENTIFY, _RESUME, _RECONNECT, _INVALID = 0, 1, 2, 6, 7, 9
_THREAD_TYPES = frozenset({10, 11, 12})
# "A thread has already been created for this message".
_THREAD_EXISTS = 160004
_PRIVATE_THREAD = 12
_VIEW_CHANNEL = 1 << 10
# Close codes after which trying again cannot help: bad token, intents or shard.
_FATAL_CLOSES = frozenset({4004, 4010, 4011, 4012, 4013, 4014})


class DiscordPlatform:
    name = "discord"
    max_message_chars = MAX_MESSAGE_CHARS
    # Without the message-content intent, Discord sends the bot nothing else typed in a thread.
    thread_note = "(Use Discord's *Reply* on this message, or mention me.)"

    def __init__(
        self,
        token: str,
        *,
        guild_ids: frozenset[str] = frozenset(),
        api_url: str = API_URL,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self._token = token
        self.guild_ids = guild_ids
        self._client = client or httpx.AsyncClient(
            base_url=api_url.rstrip("/"),
            timeout=REQUEST_TIMEOUT_SECONDS,
            headers={"Authorization": f"Bot {token}"},
        )
        self.bot_user_id = ""
        # channel id -> the parent of a thread, "" for a channel that is not one.
        self._parents: dict[str, str] = {}
        self._opened: set[str] = set()
        # What to call the thread a message will open: what it asked.
        self._titles: dict[str, str] = {}
        self._handling: set[asyncio.Task[None]] = set()
        # What resuming a dropped connection needs, so messages sent meanwhile are replayed.
        self._session_id = ""
        self._resume_url = ""
        self._sequence: int | None = None

    def address_of(self, conversation_id: str) -> str:
        return ""

    def restore_address(self, conversation_id: str, address: str) -> None:
        """The ids are enough here."""

    def admits_guest(self, message: IncomingChatMessage) -> bool:
        # A direct message names no server: only a linked person may start work from one.
        return bool(message.tenant_id) and message.tenant_id in self.guild_ids

    # -- REST ------------------------------------------------------------------------------

    async def _request(self, method: str, path: str, body: Any = None) -> httpx.Response:
        return await send(lambda: self._client.request(method, path, json=body))

    async def _thread(self, channel_id: str, message_id: str) -> str:
        """The thread on ``message_id``, opened on the first reply; its id is the message's."""
        if message_id not in self._opened:
            made = await self._request(
                "POST",
                f"/channels/{channel_id}/messages/{message_id}/threads",
                {
                    "name": self._titles.pop(message_id, "") or "Majordome",
                    "auto_archive_duration": 1440,
                },
            )
            if made.status_code != 400 or made.json().get("code") != _THREAD_EXISTS:
                made.raise_for_status()
            self._remember_thread(message_id, channel_id)
        return message_id

    def _remember_thread(self, thread_id: str, parent: str) -> None:
        if len(self._parents) > 10_000:  # looked up again when needed
            self._parents.clear()
            self._opened.clear()
        self._opened.add(thread_id)
        self._parents[thread_id] = parent

    async def is_public(self, conversation_id: str) -> bool:
        """A server channel that @everyone may view."""
        try:
            channel = await self._read(f"/channels/{conversation_id}")
            if channel.get("type") == _PRIVATE_THREAD:
                return False
            if channel.get("type") in _THREAD_TYPES:
                channel = await self._read(f"/channels/{channel['parent_id']}")
            guild_id = str(channel.get("guild_id") or "")
            if not guild_id:
                return False
            # The @everyone role and its overwrite both carry the server's id.
            roles = await self._read(f"/guilds/{guild_id}/roles")
            allowed = next(int(r["permissions"]) for r in roles if str(r["id"]) == guild_id)
            for rule in channel.get("permission_overwrites") or []:
                if str(rule.get("id")) == guild_id:
                    allowed &= ~int(rule.get("deny") or 0)
                    allowed |= int(rule.get("allow") or 0)
            return bool(allowed & _VIEW_CHANNEL)
        except (httpx.HTTPError, ValueError, KeyError, StopIteration) as err:
            logger.warning("Could not read the channel %s: %s", conversation_id, type(err).__name__)
            return False

    async def _read(self, path: str) -> Any:
        return (await self._request("GET", path)).raise_for_status().json()

    async def reply(self, conversation_id: str, thread_id: str, text: str) -> str:
        channel = await self._thread(conversation_id, thread_id) if thread_id else conversation_id
        made = await self._request(
            "POST",
            f"/channels/{channel}/messages",
            # Nothing the agent writes pings anyone: no @everyone, role or person.
            {"content": text, "allowed_mentions": {"parse": []}},
        )
        return f"{channel}/{made.raise_for_status().json()['id']}"

    async def edit(self, conversation_id: str, message_id: str, text: str) -> None:
        channel, _, message = message_id.partition("/")
        edited = await self._request(
            "PATCH",
            f"/channels/{channel}/messages/{message}",
            {"content": text, "allowed_mentions": {"parse": []}},
        )
        edited.raise_for_status()

    async def thread_before(self, message: IncomingChatMessage) -> list[ThreadMessage]:
        # Without the message-content intent, Discord shows the bot no other message's text.
        return []

    def permalink(self, message: IncomingChatMessage) -> str | None:
        place = message.tenant_id or "@me"
        return (
            f"https://discord.com/channels/{place}/{message.thread_id or message.conversation_id}"
        )

    async def _parent_of(self, channel_id: str) -> str:
        """The channel a thread belongs to, or "" when the channel is not a thread."""
        if channel_id not in self._parents:
            raw = (await self._request("GET", f"/channels/{channel_id}")).raise_for_status().json()
            parent = str(raw.get("parent_id") or "") if raw.get("type") in _THREAD_TYPES else ""
            if parent:
                self._remember_thread(channel_id, parent)
            else:
                self._parents[channel_id] = ""
        return self._parents[channel_id]

    # -- events ----------------------------------------------------------------------------

    async def message_of(self, event: dict[str, Any]) -> IncomingChatMessage | None:
        """The message a ``MESSAGE_CREATE`` addresses to the bot, or None."""
        author = event.get("author") or {}
        if author.get("bot") or event.get("webhook_id"):
            return None
        guild, channel = str(event.get("guild_id") or ""), str(event.get("channel_id") or "")
        mentioned = any(str(m.get("id")) == self.bot_user_id for m in event.get("mentions") or [])
        if guild and not mentioned:
            return None
        parent = await self._parent_of(channel) if guild else ""
        message_id = str(event.get("id") or "")
        text = re.sub(rf"<@!?{re.escape(self.bot_user_id)}>", "", str(event.get("content") or ""))
        if guild and not parent:
            self._titles[message_id] = " ".join(text.split())[:THREAD_NAME_CHARS]
            if len(self._titles) > MAX_TITLES:
                self._titles.pop(next(iter(self._titles)))
        return IncomingChatMessage(
            platform=self.name,
            conversation_id=parent or channel,
            # In a thread: the thread. In a channel: the one this message will carry.
            thread_id=(channel if parent else message_id) if guild else "",
            message_id=message_id,
            user_id=str(author.get("id") or ""),
            user_name=str(author.get("global_name") or author.get("username") or "someone"),
            text=text.strip(),
            tenant_id=guild,
            direct=not guild,
            threadless=not guild,
            files=len(event.get("attachments") or []),
        )

    async def listen(
        self, on_message: Callable[[IncomingChatMessage], Coroutine[Any, Any, None]]
    ) -> None:
        """Follow the gateway forever, resuming after a drop."""
        backoff = 1.0
        while True:
            try:
                await self._connection(on_message)
                backoff = 1.0
            except asyncio.CancelledError:
                raise
            except websockets.ConnectionClosed as err:
                code = err.rcvd.code if err.rcvd is not None else 0
                if code in _FATAL_CLOSES:
                    logger.error("Discord refused the bot for good (%s): check its token", code)
                    return
                logger.info("Discord connection closed (%s); reconnecting", code)
            except Exception as err:
                logger.warning("Discord connection lost (%s); retrying", type(err).__name__)
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, MAX_BACKOFF_SECONDS)

    async def _gateway_url(self) -> str:
        if self._resume_url and self._session_id:
            return self._resume_url
        found = (await self._request("GET", "/gateway/bot")).raise_for_status().json()
        return str(found["url"])

    async def _connection(
        self, on_message: Callable[[IncomingChatMessage], Coroutine[Any, Any, None]]
    ) -> None:
        url = f"{(await self._gateway_url()).rstrip('/')}/?v=10&encoding=json"
        async with websockets.connect(url, open_timeout=REQUEST_TIMEOUT_SECONDS) as socket:
            hello = json.loads(await socket.recv())
            interval = float((hello.get("d") or {}).get("heartbeat_interval") or 41_250) / 1000
            await socket.send(json.dumps(self._opening()))
            heart = asyncio.create_task(self._beat(socket, interval))
            try:
                async for raw in socket:
                    if not await self._take(json.loads(raw), socket, on_message):
                        return
            finally:
                heart.cancel()

    def _opening(self) -> dict[str, Any]:
        if self._session_id:
            resume = {"token": self._token, "session_id": self._session_id, "seq": self._sequence}
            return {"op": _RESUME, "d": resume}
        properties = {"os": "linux", "browser": "majordome", "device": "majordome"}
        identify = {"token": self._token, "intents": INTENTS, "properties": properties}
        return {"op": _IDENTIFY, "d": identify}

    async def _beat(self, socket: websockets.ClientConnection, interval: float) -> None:
        await asyncio.sleep(interval * random.random())
        while True:
            await socket.send(json.dumps({"op": _HEARTBEAT, "d": self._sequence}))
            await asyncio.sleep(interval)

    async def _take(
        self,
        frame: dict[str, Any],
        socket: websockets.ClientConnection,
        on_message: Callable[[IncomingChatMessage], Coroutine[Any, Any, None]],
    ) -> bool:
        """Handle one frame; False when Discord asked for a new connection."""
        op = frame.get("op")
        if frame.get("s") is not None:
            self._sequence = int(frame["s"])
        if op == _HEARTBEAT:
            await socket.send(json.dumps({"op": _HEARTBEAT, "d": self._sequence}))
        elif op == _RECONNECT:
            return False
        elif op == _INVALID:
            if not frame.get("d"):
                self._session_id, self._resume_url, self._sequence = "", "", None
            return False
        elif op == _DISPATCH:
            data = frame.get("d") or {}
            if frame.get("t") == "READY":
                self.bot_user_id = str((data.get("user") or {}).get("id") or "")
                self._session_id = str(data.get("session_id") or "")
                self._resume_url = str(data.get("resume_gateway_url") or "")
            elif frame.get("t") == "MESSAGE_CREATE":
                self._spawn(self._pass_on(data, on_message))
        return True

    async def _pass_on(
        self,
        event: dict[str, Any],
        on_message: Callable[[IncomingChatMessage], Coroutine[Any, Any, None]],
    ) -> None:
        # On its own task: looking a channel up must not hold the heartbeat's frames.
        message = await self.message_of(event)
        if message is not None and (message.text or message.files):
            await on_message(message)

    def _spawn(self, work: Coroutine[Any, Any, None]) -> None:
        task: asyncio.Task[None] = asyncio.create_task(work)
        self._handling.add(task)
        task.add_done_callback(self._handling.discard)
