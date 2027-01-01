"""Which ids name a chat platform's guest, decided in one place: what a turn may do and which
agents a person may use both ask here."""

from __future__ import annotations

from specifications.interfaces.chat import GUEST_PLATFORMS, guest_platform

__all__ = ["GUEST_PLATFORMS", "TOKEN_GUEST_PREFIX", "guest_platform", "is_guest_id"]

# The id of the member a guest API token acts as starts with this.
TOKEN_GUEST_PREFIX = "apitoken:"


def is_guest_id(user_id: str) -> bool:
    """A guest is no member: only its own sessions and those naming it are open to it."""
    return user_id.startswith(TOKEN_GUEST_PREFIX) or guest_platform(user_id) is not None
