"""How each Slack bot is doing, as the replica that connects it last reported.

One replica holds a bot's connection and any replica answers "is it connected?", so the holder
writes what it sees beside the bot (``slack_bots.connection_status``). A report nobody renews is
old news: the bot is then shown as offline, not as it last was.
"""

from __future__ import annotations

import logging
import time
from dataclasses import asdict, dataclass, field
from typing import Any, Literal

from slack_assistant.assistant import SlackAssistant

from api.services.slack_bots import SlackBotRecord, SlackBotStore

logger = logging.getLogger(__name__)

BotState = Literal["connected", "connecting", "error", "offline", "disabled"]
REPORT_SECONDS = 30.0
# Three reports missed: the replica that connected the bot is gone.
STALE_SECONDS = 3 * REPORT_SECONDS + 10
UNREADABLE_TOKENS = (
    "Its stored tokens cannot be read with this server's encryption key. Enter them again."
)


@dataclass(frozen=True)
class SlackBotStatus:
    state: BotState
    error: str = ""
    reported_at: int = 0
    counters: dict[str, int] = field(default_factory=dict)

    @classmethod
    def from_stored(cls, raw: Any) -> SlackBotStatus | None:
        if not isinstance(raw, dict) or raw.get("state") not in (
            "connected",
            "connecting",
            "error",
        ):
            return None
        counters = raw.get("counters")
        return cls(
            state=raw["state"],
            error=str(raw.get("error") or ""),
            reported_at=int(raw.get("reported_at") or 0),
            counters=dict(counters) if isinstance(counters, dict) else {},
        )

    def is_current(self, now: float) -> bool:
        return now - self.reported_at < STALE_SECONDS


def shown_status(record: SlackBotRecord, stored: Any, now: float) -> SlackBotStatus:
    """What to tell people of the bot, from its latest report."""
    if not record.enabled:
        return SlackBotStatus("disabled")
    if not (record.bot_token_fingerprint and record.app_token_fingerprint):
        return SlackBotStatus("offline", "It has no tokens yet.")
    status = SlackBotStatus.from_stored(stored)
    # Why it failed stays true until something else is reported; "connected" does not.
    if status is None or (status.state != "error" and not status.is_current(now)):
        reported_at = status.reported_at if status is not None else 0
        return SlackBotStatus("offline", "No server is connecting it.", reported_at)
    return status


async def observe(assistant: SlackAssistant) -> SlackBotStatus:
    """The bot's state on the replica that connects it."""
    if await assistant.is_connected():
        state: BotState = "connected"
    else:
        state = "error" if assistant.connection_error else "connecting"
    return SlackBotStatus(
        state,
        "" if state == "connected" else assistant.connection_error,
        int(time.time()),
        assistant.quota_counters(),
    )


async def report(store: SlackBotStore, org_id: str, bot_id: str, status: SlackBotStatus) -> None:
    """Record ``status``. Never fails what it reports on."""
    try:
        await store.save_status(org_id, bot_id, asdict(status))
    except Exception as err:
        logger.warning("Could not record the state of Slack bot %s: %s", bot_id, err)


async def report_failure(store: SlackBotStore, org_id: str, bot_id: str, error: str) -> None:
    """Record why this replica could not run the bot, unless another one is running it."""
    try:
        known = SlackBotStatus.from_stored((await store.statuses(org_id)).get(bot_id))
        now = time.time()
        if known is not None and known.state == "connected" and known.is_current(now):
            return
        await store.save_status(org_id, bot_id, asdict(SlackBotStatus("error", error, int(now))))
    except Exception as err:
        logger.warning("Could not record the failure of Slack bot %s: %s", bot_id, err)
