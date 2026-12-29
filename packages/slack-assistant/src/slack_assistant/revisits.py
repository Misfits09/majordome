"""Requests revisited: Retry, an edited or deleted request, and a direct
message that continues the last conversation.

Each one ends in ``process_incoming_request`` like any message, so admission, routing, quotas
and the turn's access checks apply unchanged; only who may do it is decided here.
"""

from __future__ import annotations

import logging
from collections import OrderedDict
from dataclasses import dataclass
from typing import Any

from slack_assistant.private_threads import PrivateThread
from slack_assistant.state import SlackAssistantState
from specifications.interfaces.session import SessionRecord

logger = logging.getLogger(__name__)

# The latest request of a session (its text and Slack message), for Retry and for edits and
# deletions of it.
LAST_REQUEST_KEY = "slack_last_request"
LAST_REQUEST_CHARS = 4000
# The old text in an edit notice is only there to show what changed.
EDIT_NOTICE_PREVIOUS_CHARS = 1000
# Direct-message conversations remembered for continuation (channel and person -> thread).
MAX_DM_THREADS = 5000


@dataclass(frozen=True)
class _Request:
    """A message that is the latest request of a session, and where it was written."""

    session_id: str
    channel_id: str
    thread_ts: str
    # Set when it was written in the requester's private DM thread.
    private: PrivateThread | None = None


class SlackRevisitsMixin(SlackAssistantState):
    """Retry, follow-ups, edited and deleted requests, continued direct messages."""

    _dm_threads: OrderedDict[tuple[str, str], tuple[str, float]]

    # Provided by the entry points.
    async def _run_in_thread(
        self,
        *,
        channel_id: str,
        thread_ts: str,
        prompt: str,
        user_id: str,
        team_id: str | None,
        message_ts: str | None = None,
        delivery: str = "",
    ) -> None:
        raise NotImplementedError

    # -- Retry --------------------------------------------------------------------------------

    async def _retry_request(self, body: dict[str, Any]) -> None:
        """Run a failed turn's request again; only its requester may.

        Each click is a request of its own: under the failed turn's id it would be taken for
        that message delivered again, and run nothing.
        """
        action = (body.get("actions") or [{}])[0]
        session_id = str(action.get("value") or "")
        clicker = str((body.get("user") or {}).get("id", ""))
        self._bind_tenant(await self._workspace_org(_team_of(body) or self.team_id or ""))
        record = await self._session_record(session_id)
        metadata = _metadata(record)
        request = metadata.get(LAST_REQUEST_KEY)
        if not (
            isinstance(request, dict)
            and request.get("text")
            and metadata.get("slack_turn_requester") == clicker
        ):
            return
        await self._run_in_thread(
            channel_id=str(metadata.get("slack_channel_id") or ""),
            thread_ts=str(metadata.get("slack_thread_ts") or ""),
            prompt=str(request["text"]),
            user_id=clicker,
            team_id=_team_of(body) or None,
            delivery=str(body.get("trigger_id") or action.get("action_ts") or ""),
        )

    # -- edited and deleted requests --------------------------------------------------------

    async def _on_message_changed(self, event: dict[str, Any]) -> None:
        """An edited request reaches the turn working on it as steering, else runs again.

        A running turn keeps the work it did and is told what changed (``edit_notice``);
        stopping it would discard work that an added ticket number or a fixed typo leaves valid.
        Without a running turn, the new text runs as a new request.

        Slack also sends ``message_changed`` when the text did not change: a link unfurled,
        a reply updating a thread root's reply count, file metadata. Only a new text is an
        edit; ``edited`` alone is not enough, since it stays on every later change.
        """
        message = event.get("message") or {}
        if message.get("bot_id") or not message.get("user"):
            return
        previous = event.get("previous_message") or {}
        if str(message.get("text") or "") == str(previous.get("text") or ""):
            return
        ts = str(message.get("ts") or "")
        found = await self._session_of_request(event, message, ts)
        if found is None:
            return
        request: dict[str, Any] = {
            "message_ts": ts,
            "edited_from": str(previous.get("text") or ""),
            "delivery": str((message.get("edited") or {}).get("ts") or event.get("event_ts") or ""),
        }
        team_id = str(event.get("team") or message.get("team") or "") or None
        text = str(message.get("text") or "")
        if found.private is not None:
            await self._ask_in_private_thread(found.private, text, team_id=team_id, **request)
            return
        await self.process_incoming_request(
            channel_id=found.channel_id,
            thread_ts=found.thread_ts,
            raw_text=text,
            say_fn=self._thread_say(found.channel_id),
            user_id=str(message["user"]),
            channel_type=event.get("channel_type"),
            team_id=team_id,
            **request,
        )

    async def _on_message_deleted(self, event: dict[str, Any]) -> None:
        """Deleting the request of a running turn stops that turn."""
        previous = event.get("previous_message") or {}
        ts = str(event.get("deleted_ts") or previous.get("ts") or "")
        found = await self._session_of_request(event, previous, ts)
        if found is None or not await self._is_working(found.session_id):
            return
        self._stop_notices[found.session_id] = "⏹️ Stopped: the request was deleted."
        if self._stop_session_fn is not None:
            # What was queued behind the turn would otherwise start as it ends.
            await self._stop_session_fn(found.session_id)
        await self.orchestrator.cancel_turn(found.session_id)

    async def _session_of_request(
        self, event: dict[str, Any], message: dict[str, Any], ts: str
    ) -> _Request | None:
        """The session whose latest request is the message ``ts``, when the person who wrote
        it is the one who started that session's latest turn."""
        channel_id = str(event.get("channel") or "")
        user_id = str(message.get("user") or "")
        thread_ts = str(message.get("thread_ts") or ts)
        if not (channel_id and user_id and ts and self.session_store is not None):
            return None
        team = str(event.get("team") or self.team_id or "")
        self._bind_tenant(await self._workspace_org(team))
        thread = await self._private_thread_at(channel_id, thread_ts, team)
        candidates = (
            [(thread.session_id, thread)]
            if thread is not None
            else [
                (self.get_session_id(channel_id, thread_ts, private_for=private_for), None)
                for private_for in (user_id, None)
            ]
        )
        for session_id, private in candidates:
            metadata = _metadata(await self._session_record(session_id))
            request = metadata.get(LAST_REQUEST_KEY)
            if (
                isinstance(request, dict)
                and request.get("ts") == ts
                and metadata.get("slack_turn_requester") == user_id
            ):
                return _Request(session_id, channel_id, thread_ts, private)
        return None

    # -- direct messages that continue the last conversation --------------------------------

    def _continued_dm_thread(
        self, channel_id: str, user_id: str, ts: str, window_minutes: int
    ) -> str | None:
        """The thread whose session a top-level direct message continues, or None for a new
        one. Remembered in memory on the bot's leader, which receives every message: after a
        restart the next message starts a new session, which is what the setting's 0 does."""
        key = (channel_id, user_id)
        now = self._clock()
        known = self._dm_threads.pop(key, None)
        continued = (
            known[0]
            if known is not None and window_minutes and now - known[1] < window_minutes * 60
            else None
        )
        self._dm_threads[key] = (continued or ts, now)
        while len(self._dm_threads) > MAX_DM_THREADS:
            self._dm_threads.popitem(last=False)
        return continued

    # -- shared ------------------------------------------------------------------------------

    async def _session_record(self, session_id: str) -> SessionRecord | None:
        if self.session_store is None or not session_id:
            return None
        try:
            return await self.session_store.get_session(session_id, include_history=False)
        except Exception as err:
            logger.warning("Could not read Slack session %s: %s", session_id, err)
            return None

    def _thread_say(self, channel_id: str) -> Any:
        client = self.app.client

        async def say(**kwargs: Any) -> Any:
            return await client.chat_postMessage(channel=channel_id, **kwargs)

        return say


def edit_notice(new_prompt: str, previous_text: str) -> str:
    """What a running turn is told when the request it works on is edited."""
    before = previous_text[:EDIT_NOTICE_PREVIOUS_CHARS]
    return (
        "[The person edited the request you are working on. Keep the work that is still valid "
        "and follow the new text.]\n"
        f"Previous text: {before}\n"
        f"New text: {new_prompt}"
    )


def remember_request(text: str, ts: str) -> dict[str, str]:
    """The ``slack_last_request`` value of a request."""
    return {"text": text[:LAST_REQUEST_CHARS], "ts": ts}


def _metadata(record: SessionRecord | None) -> dict[str, Any]:
    return record.metadata if record is not None and isinstance(record.metadata, dict) else {}


def _team_of(body: dict[str, Any]) -> str:
    return str(
        (body.get("team") or {}).get("id")
        or (body.get("user") or {}).get("team_id")
        or body.get("team_id")
        or ""
    )
