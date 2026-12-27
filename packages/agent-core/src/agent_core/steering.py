"""Messages a person sends while the turn of their session runs, taken at its next step."""

from __future__ import annotations

from typing import Any

from specifications.interfaces.agent import SteeringMessage


def steering_payload(message: SteeringMessage) -> dict[str, Any]:
    return {
        "content": message.content,
        "message_id": message.message_id,
        "author_user_id": message.author_user_id,
    }


class SteeringInbox:
    """What waits for each live turn of this process."""

    def __init__(self) -> None:
        self._live: set[str] = set()
        self._waiting: dict[str, list[SteeringMessage]] = {}
        # Messages handed to the live turn, so none is given to it twice.
        self._given: dict[str, set[str]] = {}

    def is_open(self, session_id: str) -> bool:
        return session_id in self._live

    def open(self, session_id: str) -> None:
        self._live.add(session_id)

    def close(self, session_id: str) -> list[SteeringMessage]:
        """End the session's turn; returns the messages it did not take."""
        self._live.discard(session_id)
        self._given.pop(session_id, None)
        return self.take(session_id)

    def add(self, session_id: str, message: SteeringMessage) -> bool:
        """``False`` when no turn is there to take it."""
        if session_id not in self._live:
            return False
        given = self._given.setdefault(session_id, set())
        if message.message_id and message.message_id in given:
            return True
        given.add(message.message_id or "")
        self._waiting.setdefault(session_id, []).append(message)
        return True

    def withdraw(self, session_id: str, message_id: str) -> None:
        """Drop a message the turn has not taken yet (the person withdrew it)."""
        if pending := self._waiting.get(session_id):
            self._waiting[session_id] = [m for m in pending if m.message_id != message_id]

    def take(self, session_id: str) -> list[SteeringMessage]:
        return self._waiting.pop(session_id, [])
