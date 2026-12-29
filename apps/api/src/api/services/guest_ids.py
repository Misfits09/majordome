"""Which ids name a chat platform's guest, decided in one place: what a turn may do and which
agents a person may use both ask here."""

from __future__ import annotations

from specifications.interfaces.chat import CHAT_PLATFORMS

# A guest member's id starts with the platform it came from (``slack_link``).
GUEST_PLATFORMS = ("slack", *CHAT_PLATFORMS)


def guest_platform(user_id: str) -> str | None:
    """The chat platform a guest's id names; None for a member's."""
    prefix, separator, _ = user_id.partition(":")
    return prefix if separator and prefix in GUEST_PLATFORMS else None
