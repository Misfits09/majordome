"""Mattermost: a bot account's WebSocket events in, REST replies out.

The bot answers direct messages, posts that mention it, and replies in a thread where it already
works (``works_in``). Configured by ``MATTERMOST_URL`` and ``MATTERMOST_BOT_TOKEN`` (a bot
account's access token); every request carries a timeout and the socket reconnects with backoff.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from collections.abc import Awaitable, Callable, Coroutine
from dataclasses import replace
from typing import Any

import httpx
import websockets

from chat_bridges.retry import send
from specifications.interfaces.chat import IncomingChatMessage, ThreadMessage

logger = logging.getLogger(__name__)

WorksIn = Callable[[str, str], Awaitable[bool]]
OnMessage = Callable[[IncomingChatMessage], Coroutine[Any, Any, None]]

REQUEST_TIMEOUT_SECONDS = 15.0
MAX_BACKOFF_SECONDS = 60.0
# How far back, and how many posts per channel, are fetched after the socket was down.
CATCH_UP_SECONDS = 600
CATCH_UP_POSTS = 30
# The most earlier posts of a thread handed on.
THREAD_POSTS = 20
# Mattermost's default ``MaxPostSize`` is 16,383 characters; kept below it.
MAX_MESSAGE_CHARS = 15_000


# Mattermost notifies the whole channel for these, wherever they stand in a message's text; no
# setting of a post turns that off. It trims ``.-_:`` around a word and splits it at ``.-:``, so
# only a letter or a digit beside one makes it another word.
_BROADCAST = re.compile(r"(?<![^\W_])@(?=(?:channel|all|here)(?![^\W_]))", re.I)


def _quiet(text: str) -> str:
    """``text`` as it reads, notifying nobody: a zero-width space after the at sign."""
    return _BROADCAST.sub("@\u200b", text)


class MattermostPlatform:
    name = "mattermost"
    max_message_chars = MAX_MESSAGE_CHARS
    thread_note = ""

    def __init__(self, url: str, token: str, client: httpx.AsyncClient | None = None) -> None:
        self.url = url.rstrip("/")
        self._token = token
        self._client = client or httpx.AsyncClient(
            base_url=f"{self.url}/api/v4",
            timeout=REQUEST_TIMEOUT_SECONDS,
            headers={"Authorization": f"Bearer {token}"},
        )
        self.bot_user_id = ""
        self.bot_username = ""
        # When the newest post heard was made: what came after it may have been missed.
        self._latest_post_ms = 0
        # Messages being answered: kept so a task is not collected before it ends.
        self._handling: set[asyncio.Task[None]] = set()

    async def identify(self) -> None:
        me = (await self._client.get("/users/me")).raise_for_status().json()
        self.bot_user_id, self.bot_username = str(me["id"]), str(me.get("username") or "")

    def address_of(self, conversation_id: str) -> str:
        return ""

    def restore_address(self, conversation_id: str, address: str) -> None:
        """The ids are enough here."""

    def admits_guest(self, message: IncomingChatMessage) -> bool:
        # Only people of the organization's own server reach the bot.
        return True

    async def is_public(self, conversation_id: str) -> bool:
        try:
            made = await send(lambda: self._client.get(f"/channels/{conversation_id}"))
            return str(made.raise_for_status().json().get("type")) == "O"
        except (httpx.HTTPError, ValueError) as err:
            logger.warning("Could not read the channel %s: %s", conversation_id, type(err).__name__)
            return False

    async def reply(self, conversation_id: str, thread_id: str, text: str) -> str:
        body = {"channel_id": conversation_id, "message": _quiet(text), "root_id": thread_id}
        made = await send(lambda: self._client.post("/posts", json=body))
        return str(made.raise_for_status().json()["id"])

    def permalink(self, message: IncomingChatMessage) -> str | None:
        return f"{self.url}/_redirect/pl/{message.thread_id}"

    async def edit(self, conversation_id: str, message_id: str, text: str) -> None:
        url, body = f"/posts/{message_id}/patch", {"message": _quiet(text)}
        (await send(lambda: self._client.put(url, json=body))).raise_for_status()

    async def message_of(
        self, event: dict[str, Any], works_in: WorksIn
    ) -> IncomingChatMessage | None:
        """The message a ``posted`` event addresses to the bot, or None."""
        if event.get("event") != "posted":
            return None
        data = event.get("data") or {}
        try:
            post = json.loads(str(data.get("post") or "{}"))
        except ValueError:
            return None
        if not post:
            return None
        self._latest_post_ms = max(self._latest_post_ms, int(post.get("create_at") or 0))
        return await self._addressed(
            post,
            works_in,
            direct=data.get("channel_type") == "D",
            sender=str(data.get("sender_name") or ""),
            team_id=str(data.get("team_id") or ""),
        )

    async def _addressed(
        self,
        post: dict[str, Any],
        works_in: WorksIn,
        *,
        direct: bool,
        sender: str,
        team_id: str,
    ) -> IncomingChatMessage | None:
        """``post`` as a message to the bot: a person's (two bots would answer each other for
        ever) that is direct, mentions it, or continues a thread it works in."""
        if not self._written_by_a_person(post):
            return None
        text = str(post.get("message") or "")
        channel, root = str(post.get("channel_id") or ""), str(post.get("root_id") or "")
        mentioned = bool(self.bot_username) and f"@{self.bot_username}" in text
        if not (direct or mentioned or (root and await works_in(channel, root))):
            return None
        return IncomingChatMessage(
            platform=self.name,
            conversation_id=channel,
            thread_id=root or str(post.get("id")),
            message_id=str(post.get("id")),
            user_id=str(post.get("user_id")),
            user_name=(sender or str(post.get("user_id"))).lstrip("@"),
            text=text.replace(f"@{self.bot_username}", "").strip() if self.bot_username else text,
            tenant_id=team_id,
            direct=direct,
            files=len(post.get("file_ids") or []),
            unprompted=not (direct or mentioned),
        )

    async def thread_before(self, message: IncomingChatMessage) -> list[ThreadMessage]:
        if message.thread_id == message.message_id:
            return []
        try:
            thread = await self._read(f"/posts/{message.thread_id}/thread")
            posts = sorted(
                (thread.get("posts") or {}).values(), key=lambda p: int(p.get("create_at") or 0)
            )
            ids = [str(p.get("id")) for p in posts]
            if message.message_id in ids:
                posts = posts[: ids.index(message.message_id)]
            # Other bots' posts stay: "fix this" may well be about what CI reported.
            earlier = [
                p for p in posts if not p.get("type") and p.get("user_id") != self.bot_user_id
            ][-THREAD_POSTS:]
            if not earlier:
                return []
            authors = list({str(p.get("user_id")) for p in earlier})
            found = await send(lambda: self._client.post("/users/ids", json=authors))
            names = {str(u["id"]): str(u["username"]) for u in found.raise_for_status().json()}
        except (httpx.HTTPError, ValueError, KeyError) as err:
            logger.warning("Could not read a Mattermost thread: %s", type(err).__name__)
            return []
        return [
            ThreadMessage(names.get(str(p.get("user_id")), "someone"), str(p.get("message") or ""))
            for p in earlier
        ]

    def _written_by_a_person(self, post: dict[str, Any]) -> bool:
        """Not the bot's own post, a system message, another bot's or a webhook's."""
        props = post.get("props") or {}
        automated = any(str(props.get(k)) == "true" for k in ("from_bot", "from_webhook"))
        return not (post.get("user_id") == self.bot_user_id or post.get("type") or automated)

    async def listen(self, on_message: OnMessage, works_in: WorksIn, since_ms: int = 0) -> None:
        """Follow the bot's WebSocket events forever, reconnecting after a failure.

        What was posted while the socket was down is fetched once it is up again (at most the
        last ``CATCH_UP_SECONDS``); ``since_ms`` asks the same of the first connection, for a
        process that takes over from another."""
        backoff = 1.0
        socket_url = (
            self.url.replace("https://", "wss://").replace("http://", "ws://") + "/api/v4/websocket"
        )
        self._latest_post_ms = since_ms
        while True:
            try:
                if not self.bot_user_id:
                    await self.identify()
                async with websockets.connect(
                    socket_url,
                    additional_headers={"Authorization": f"Bearer {self._token}"},
                    open_timeout=REQUEST_TIMEOUT_SECONDS,
                ) as socket:
                    backoff = 1.0
                    if self._latest_post_ms:
                        oldest = int((time.time() - CATCH_UP_SECONDS) * 1000)
                        missed_since = max(self._latest_post_ms, oldest)
                        self._spawn(self._catch_up(missed_since, on_message, works_in))
                    else:
                        self._latest_post_ms = int(time.time() * 1000)
                    async for raw in socket:
                        self._spawn(self._pass_on(json.loads(raw), on_message, works_in))
            except asyncio.CancelledError:
                raise
            except Exception as err:
                logger.warning("Mattermost connection lost (%s); retrying in %.0fs", err, backoff)
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, MAX_BACKOFF_SECONDS)

    def _spawn(self, work: Coroutine[Any, Any, None]) -> None:
        task: asyncio.Task[None] = asyncio.create_task(work)
        self._handling.add(task)
        task.add_done_callback(self._handling.discard)

    async def _pass_on(
        self, event: dict[str, Any], on_message: OnMessage, works_in: WorksIn
    ) -> None:
        # On its own task: looking a thread up must not hold the socket.
        try:
            message = await self.message_of(event, works_in)
        except Exception:
            logger.exception("A Mattermost post could not be read")
            return
        if message is not None:
            await on_message(message)

    async def _read(self, path: str) -> Any:
        return (await send(lambda: self._client.get(path))).raise_for_status().json()

    async def _channels_posted_in(self, since_ms: int) -> dict[str, dict[str, Any]]:
        channels: dict[str, dict[str, Any]] = {}
        for team in await self._read("/users/me/teams"):
            for channel in await self._read(f"/users/me/teams/{team['id']}/channels"):
                if int(channel.get("last_post_at") or 0) > since_ms:
                    channels[str(channel["id"])] = channel
        return channels

    async def _catch_up(self, since_ms: int, on_message: OnMessage, works_in: WorksIn) -> None:
        """Take what was posted after ``since_ms``, oldest first."""
        try:
            for channel_id, channel in (await self._channels_posted_in(since_ms)).items():
                found = await self._read(f"/channels/{channel_id}/posts?since={since_ms}")
                # ``since`` returns edited posts too: only the new ones were missed.
                posts = sorted(
                    (
                        p
                        for p in (found.get("posts") or {}).values()
                        if int(p.get("create_at") or 0) > since_ms and not p.get("delete_at")
                    ),
                    key=lambda p: int(p["create_at"]),
                )
                for post in posts[-CATCH_UP_POSTS:]:
                    await self._take_missed(post, channel, on_message, works_in)
        except Exception:
            logger.exception("Could not fetch missed Mattermost posts")

    async def _take_missed(
        self,
        post: dict[str, Any],
        channel: dict[str, Any],
        on_message: OnMessage,
        works_in: WorksIn,
    ) -> None:
        if not self._written_by_a_person(post):
            return
        direct = channel.get("type") == "D"
        message = await self._addressed(
            post, works_in, direct=direct, sender="", team_id=str(channel.get("team_id") or "")
        )
        if message is None:
            return
        user = await self._read(f"/users/{message.user_id}")
        if not user.get("is_bot"):
            name = str(user.get("username") or message.user_id)
            self._spawn(on_message(replace(message, user_name=name)))
