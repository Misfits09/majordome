"""What a turn may read in Slack, and where what it posts may go (``SlackAccess``).

* In a Slack thread: its own conversation, the allowlisted channels and public channels. A thread
  in a private channel (or a group DM) posts nowhere else.
* A session only its owner sees, with their Slack account connected: whatever that person can
  read, read with their own token, so Slack itself is the boundary.
* Any other session (shared, a team's or the organization's mission, or no connected account):
  public channels and the channel its mission is bound to, through the bot. A bound private
  channel then receives everything the turn posts, and nothing goes anywhere else.

The member's token is asked for at each call, so disconnecting stops the next read.
"""

from __future__ import annotations

import logging
from typing import Any

from agent_core.context import current_execution_ctx
from slack_sdk.web.async_client import AsyncWebClient

from slack_assistant.state import SlackAssistantState
from specifications.interfaces.agent import SlackAccess

logger = logging.getLogger(__name__)

SLACK_TIMEOUT_SECONDS = 10
CONNECT_HINT = "Connect your Slack account in Majordome (Settings > Slack)"


def _data(response: Any) -> dict[str, Any]:
    data = response.data if hasattr(response, "data") else response
    return data if isinstance(data, dict) else {}


class SlackReadAccessMixin(SlackAssistantState):
    """The read boundary of the Slack tools and the confinement of what a turn posts."""

    def _slack_access(self) -> SlackAccess:
        ctx = current_execution_ctx.get()
        access = getattr(getattr(ctx, "policy", None), "slack", None)
        return access if isinstance(access, SlackAccess) else SlackAccess()

    async def _member_token(self) -> str | None:
        """The connected token of the member whose own session this is, else ``None``."""
        access = self._slack_access()
        ctx = current_execution_ctx.get()
        if access.mode != "member" or not access.member_id or ctx is None:
            return None
        if self._member_token_fn is None:
            return None
        try:
            return await self._member_token_fn(ctx.tenant_org_id, access.member_id)
        except Exception as err:  # an unreadable credential reads like no connection
            logger.warning("Member Slack token unavailable: %s", type(err).__name__)
            return None

    async def _read_client(self) -> Any:
        """The client reads go through: the member's own outside a Slack thread, else the bot."""
        if self._current_slack_context() is None:
            token = await self._member_token()
            if token:
                return AsyncWebClient(token=token, timeout=SLACK_TIMEOUT_SECONDS)
        return self.app.client

    async def _channel_info(self, channel: str) -> dict[str, Any]:
        """``conversations.info`` as the bot sees it; empty when the bot cannot see it."""
        try:
            info = _data(await self.app.client.conversations_info(channel=channel)).get("channel")
        except Exception as err:
            logger.info("conversations.info for %s failed: %s", channel, err)
            return {}
        return info if isinstance(info, dict) else {}

    async def _is_public_channel(self, channel: str) -> bool:
        info = await self._channel_info(channel)
        return bool(info.get("is_channel")) and not info.get("is_private")

    async def _readable_channel(self, channel: str) -> bool:
        """Whether the agent may read ``channel`` from where it is working."""
        current = self._current_slack_context()
        if current is not None:
            if channel == current[0] or await self._outbound_channel_allowed(channel):
                return True
            return await self._is_public_channel(channel)
        if await self._member_token():
            # The member's own token: Slack refuses what they may not read.
            return True
        if channel in self._slack_access().bound_channels:
            return True
        return await self._is_public_channel(channel)

    def _read_refusal(self, channel: str) -> str:
        """Why a read of ``channel`` was refused, in terms of the rule that refused it."""
        if self._current_slack_context() is not None:
            return f"Blocked: {channel} is private and not the conversation you are in."
        if self._slack_access().mode == "member":
            return (
                f"Blocked: {channel} is not a public channel. {CONNECT_HINT} to read the "
                "channels you are in from your own sessions."
            )
        return (
            f"Blocked: {channel} is not a public channel. Others see this session, so it reads "
            "public channels and the channels its mission is bound to (`bind <mission id>`, run "
            "in each channel), nothing else private."
        )

    async def _confined_to(self) -> frozenset[str] | None:
        """The channels everything the turn posts must go to, if any: the private channel (or
        group DM) of its Slack thread, or its mission's bound channels when one is private."""
        current = self._current_slack_context()
        if current is not None:
            info = await self._channel_info(current[0])
            private = bool(info.get("is_private") or info.get("is_mpim")) and not info.get("is_im")
            return frozenset({current[0]}) if private else None
        access = self._slack_access()
        return access.bound_channels if access.confined else None
