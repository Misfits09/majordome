"""An organization's Slack policy, and what someone who is not a member may do under it.

Read from the settings, so a turn rebuilt without its Slack request (after a restart, on another
replica, from a pull request's event) keeps to what its channel allows.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from dataclasses import replace
from typing import Any

from config_engine import Preset
from slack_assistant.admission import GUEST, turn_limits
from slack_assistant.config import SlackAssistantSettings
from slack_assistant.policy import SlackOrgPolicy

from api.services.settings import resolve_settings
from api.services.slack_bots import SlackBotStore
from specifications.interfaces.agent import TurnOverlay
from specifications.interfaces.session import SessionRecord

logger = logging.getLogger(__name__)


async def slack_policy(
    db_mgr: Any, org_id: str, bot_id: str = "", overrides: Mapping[str, Any] | None = None
) -> SlackOrgPolicy:
    """The organization's Slack policy (the ``slack`` settings), with the bot's overrides as a
    preset: a key the organization locked keeps the organization's value."""
    presets = (Preset(f"slack_bot:{bot_id}", dict(overrides or {})),) if bot_id else ()
    resolved = await resolve_settings(db_mgr, org_id, "slack", presets=presets)
    return SlackOrgPolicy.from_settings(resolved.effective)


async def slack_guest_overlay(db_mgr: Any, record: SessionRecord) -> TurnOverlay:
    """What an unlinked person's turn may do in the session's channel, as its settings are now.

    When they cannot be read, or the thread's bot is gone and its overrides with it, the turn
    keeps no tool but the ones no list takes away: it can only answer.
    """
    metadata = record.metadata or {}
    org_id, bot_id = record.tenant_org_id, str(metadata.get("slack_bot_id") or "")
    try:
        bot = await SlackBotStore(db_mgr).get(org_id, bot_id) if bot_id else None
        if bot_id and bot is None:
            raise LookupError(f"Slack bot {bot_id} does not exist")
        policy = await slack_policy(db_mgr, org_id, bot_id, bot.policy if bot else None)
        if bot is not None and bot.agent_id:
            policy = replace(policy, default_agent_persona=bot.agent_id)
    except Exception as err:
        logger.warning("No Slack policy for %s, its turn gets no tool: %s", record.session_id, err)
        policy = SlackOrgPolicy(readable=False)
    channel = "" if metadata.get("slack_is_dm") else str(metadata.get("slack_channel_id") or "")
    limits = turn_limits(SlackAssistantSettings(), policy, channel, GUEST)
    about = "You are working in a Slack thread."
    return replace(limits, stable_suffix=f"{about} {limits.stable_suffix}")
