"""Which ids name a chat platform's guest, decided in one place: what a turn may do and which
agents a person may use both ask here."""

from __future__ import annotations

from specifications.interfaces.chat import GUEST_PLATFORMS, guest_platform

__all__ = ["GUEST_PLATFORMS", "guest_platform"]
