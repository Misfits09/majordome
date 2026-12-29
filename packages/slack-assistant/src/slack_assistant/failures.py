"""Telling a person that what they asked for in Slack failed before it became a turn.

Whatever a handler lets through (Slack refusing a post, a database out of reach) ends here:
the person who wrote or clicked is told, and only they.
"""

from __future__ import annotations

import logging
from typing import Any

from slack_bolt.context.respond.async_respond import AsyncRespond
from slack_sdk.errors import SlackApiError

from slack_assistant.state import SlackAssistantState

logger = logging.getLogger(__name__)

FAILED_NOTICE = "⚠️ Something went wrong on my side, so I did not handle that. Please try again."
# Slack's answers when the bot is not in the conversation it writes to.
ABSENT = frozenset({"not_in_channel", "channel_not_found"})


def slack_error_code(err: Exception) -> str:
    return str(err.response.get("error") or "") if isinstance(err, SlackApiError) else ""


class SlackFailuresMixin(SlackAssistantState):
    def _register_error_handler(self) -> None:
        @self.app.error
        async def handle_error(
            error: Exception, body: dict[str, Any], respond: AsyncRespond
        ) -> None:
            logger.error("A Slack request failed: %s", type(error).__name__, exc_info=error)
            try:
                await self._tell_it_failed(body, respond, error)
            except Exception as err:
                logger.warning("Could not tell a Slack user of a failure: %s", type(err).__name__)

    async def _tell_it_failed(
        self, body: dict[str, Any], respond: AsyncRespond, error: Exception
    ) -> None:
        absent = slack_error_code(error) in ABSENT
        text = self._invite_first() if absent else FAILED_NOTICE
        # A command, a click or a shortcut brings an address that works in any channel.
        if body.get("response_url"):
            await respond(text=text, response_type="ephemeral", replace_original=False)
            return
        event = body.get("event") or {}
        if not self._is_addressed(event):
            return
        channel, thread_ts = str(event["channel"]), str(event.get("thread_ts") or "")
        client = self.app.client
        if event.get("channel_type") == "im":
            thread_ts = thread_ts or str(event.get("ts") or "")
            await client.chat_postMessage(channel=channel, text=text, thread_ts=thread_ts)
        else:
            await client.chat_postEphemeral(
                channel=channel, user=str(event["user"]), text=text, thread_ts=thread_ts or None
            )

    def _is_addressed(self, event: dict[str, Any]) -> bool:
        """Whether the person expects an answer: people's messages to each other, which the bot
        also receives, never bring them a notice."""
        if not (event.get("channel") and event.get("user")) or event.get("bot_id"):
            return False
        if event.get("type") == "app_mention":
            return True
        if event.get("type") != "message" or event.get("subtype") not in (None, "", "file_share"):
            return False
        return event.get("channel_type") == "im" or self._listens_to(event)

    def _invite_first(self) -> str:
        return (
            f"I am not in this channel, so I cannot answer here: invite me (`/invite "
            f"@{self.bot_name}`) and try again, or write to me directly."
        )

    async def _may_answer_in(self, channel_id: str) -> bool:
        """Whether the bot is in the conversation. When Slack does not say, it is tried."""
        try:
            response = await self.app.client.conversations_info(channel=channel_id)
        except Exception as err:
            return slack_error_code(err) not in ABSENT
        info = response.get("channel")
        if not isinstance(info, dict) or info.get("is_im") or info.get("is_mpim"):
            return True
        return info.get("is_member") is not False
