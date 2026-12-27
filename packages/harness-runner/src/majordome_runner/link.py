"""Messages between a runner and the platform that outlive a dropped connection.

Each side numbers what it sends and keeps it until the other says it has it. A new connection
that carries the same link sends again what was not acknowledged, and what arrives twice is
dropped, so a turn goes on as if nothing happened. The runner and the platform both use this.

Control messages (``hello``, ``welcome``, ``ping``, ``pong``, ``ack``) are never numbered.
"""

from __future__ import annotations

import json
from collections import deque
from typing import Any

# How long either side waits for the connection to come back before giving the jobs up.
RESUME_GRACE_SECONDS = 120.0
# Past this much unacknowledged, a job's output is left in its pipe until there is room.
KEPT_BYTES = 32 * 1024 * 1024
# An acknowledgement after this many messages (and with every ping).
ACK_EVERY = 16


class Link:
    """One side's numbering of what it sent and received."""

    def __init__(self) -> None:
        self.sent = 0
        self.received = 0
        self._acknowledged_to_peer = 0
        self._kept: deque[tuple[int, dict[str, Any], int]] = deque()
        self._bytes = 0

    def stamp(self, message: dict[str, Any]) -> dict[str, Any]:
        """``message`` numbered, and kept until the other side acknowledges it."""
        self.sent += 1
        numbered = {**message, "seq": self.sent}
        size = len(json.dumps(numbered))
        self._kept.append((self.sent, numbered, size))
        self._bytes += size
        return numbered

    def take(self, message: dict[str, Any]) -> bool:
        """False for a message already received."""
        seq = message.get("seq")
        if not isinstance(seq, int):
            return True
        if seq <= self.received:
            return False
        self.received = seq
        return True

    def acknowledgement(self) -> int | None:
        """What to acknowledge now, or ``None`` when it can wait."""
        if self.received - self._acknowledged_to_peer < ACK_EVERY:
            return None
        self._acknowledged_to_peer = self.received
        return self.received

    def acknowledged(self, seq: object) -> None:
        while isinstance(seq, int) and self._kept and self._kept[0][0] <= seq:
            self._bytes -= self._kept.popleft()[2]

    def kept(self) -> list[dict[str, Any]]:
        """What the other side may not have, oldest first."""
        return [message for _, message, _ in self._kept]

    @property
    def full(self) -> bool:
        return self._bytes > KEPT_BYTES
