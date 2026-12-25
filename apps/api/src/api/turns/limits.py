"""What the person behind a turn may do, kept with the session and with each held message.

A transport (Slack, a chat platform) limits a turn through its ``TurnOverlay``. A restart, a
wake, an event, a queued message or another replica rebuilds that turn from what is stored here,
never from who owns the session: when nothing says whose limits apply, the strictest do.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from api.services.slack_limits import slack_guest_overlay
from specifications.interfaces.agent import TurnOverlay
from specifications.interfaces.chat import CHAT_PLATFORMS
from specifications.interfaces.session import TURN_LIMITS_KEY, SessionRecord, SessionSource

# The people whose limits a session remembers; the longest silent are forgotten (then strictest).
_REMEMBERED_AUTHORS = 20
_GUEST_PREFIXES = ("slack", *CHAT_PLATFORMS)
_SHARED_SLACK_GUEST = "slack_global"

SOLE_REASON = (
    "The running work uses another member's own runner or subscription, which runs only their "
    "messages. Yours waits for a turn of its own."
)
PUBLISHES_REASON = (
    "The running work publishes as another member. Your message waits for a turn of its own."
)
LIMITS_REASON = (
    "The running work may do more than you may here. Your message waits for a turn of its own."
)


@dataclass(frozen=True)
class TurnLimits:
    author: str | None
    overlay: TurnOverlay | None  # None: as in the web app
    # The one member the turn runs for, on their own runner or subscription: nobody else may put a
    # word in it. For a turn nobody asked for, its owner, whom ``author`` does not name.
    sole: str | None = None


def guest_platform(user_id: str) -> str | None:
    """The chat platform a guest's id names; None for a member's."""
    prefix, separator, _ = user_id.partition(":")
    return prefix if separator and prefix in _GUEST_PREFIXES else None


def is_guest(user_id: str | None) -> bool:
    """Whether the id is a chat platform's guest, not a member."""
    return user_id == _SHARED_SLACK_GUEST or guest_platform(user_id or "") is not None


def remember(record: SessionRecord, limits: TurnLimits) -> None:
    """Note on the session what the turn about to run may do."""
    author = limits.author or ""
    others = [entry for entry in _entries(record) if entry.get("author") != author]
    overlay = None if limits.overlay is None else limits.overlay.stored()
    newest = [*others, {"author": author, "overlay": overlay, "sole": limits.sole}]
    record.metadata[TURN_LIMITS_KEY] = {"last": author, "recent": newest[-_REMEMBERED_AUTHORS:]}


def _entries(record: SessionRecord) -> list[dict[str, Any]]:
    kept = (record.metadata or {}).get(TURN_LIMITS_KEY) or {}
    return [entry for entry in kept.get("recent") or [] if isinstance(entry, dict)]


def _limits_in(entry: dict[str, Any]) -> TurnLimits:
    stored = entry.get("overlay")
    overlay = None if stored is None else TurnOverlay.from_stored(stored)
    return TurnLimits(str(entry.get("author") or "") or None, overlay, entry.get("sole") or None)


def limits_of(record: SessionRecord, author: str | None) -> TurnLimits | None:
    """The limits ``author``'s latest turn ran under; None when the session does not say."""
    found = [e for e in _entries(record) if e.get("author") == (author or "")]
    return _limits_in(found[-1]) if found else None


def last_limits(record: SessionRecord) -> TurnLimits | None:
    kept = (record.metadata or {}).get(TURN_LIMITS_KEY) or {}
    return limits_of(record, str(kept["last"]) or None) if "last" in kept else None


def last_guest_limits(record: SessionRecord) -> TurnOverlay | None:
    """In a session a guest owns: what its latest turn for a guest, or for nobody (which runs
    under a guest's limits), could do. A member's turns in between lend it nothing."""
    for entry in reversed(_entries(record)):
        limits = _limits_in(entry)
        if limits.overlay is not None and (limits.author is None or is_guest(limits.author)):
            return limits.overlay
    return None


async def strictest(db_mgr: Any, record: SessionRecord) -> TurnOverlay | None:
    """For a turn whose person's limits nobody can tell: a guest's, wherever a chat platform's
    people reach the session (in Slack, with what its channel allows today); none in a session
    only the web app drives."""
    metadata = record.metadata or {}
    if record.source == SessionSource.SLACK or metadata.get("slack_channel_id"):
        return await slack_guest_overlay(db_mgr, record)
    reached_from_chat = (
        record.source == SessionSource.CHAT
        or bool(metadata.get("chat_platform"))
        or is_guest(record.tenant_user_id)
    )
    return TurnOverlay().for_guest() if reached_from_chat else None


def join_refusal(
    running: TurnLimits | None, author: str | None, overlay: TurnOverlay | None
) -> str | None:
    """Why a message of ``author``, under ``overlay``, may not join the running turn."""
    if running is None:
        return None if overlay is None else LIMITS_REASON
    if running.sole is not None and author != running.sole:
        return SOLE_REASON
    # A guest's rights are the channel's, not their account's: compared like anyone else's.
    if author is not None and author in (running.author, running.sole) and not is_guest(author):
        return None
    if running.overlay is not None and running.overlay.publish_as_user_id not in (None, author):
        return PUBLISHES_REASON
    if overlay is None or overlay.allows_all_of(running.overlay or TurnOverlay()):
        return None
    return LIMITS_REASON
