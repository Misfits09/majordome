"""Durable LLM transcript contract.

The *transcript* is the exact message list the model sees (system notices, user turns,
assistant tool calls, tool results, assistant answers). It is distinct from the UI history
on the session record, which only keeps what the cockpit renders. The orchestrator
appends to it as a turn progresses and rehydrates from it after a restart, a fork, or on
another replica.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Sequence

from specifications.interfaces.llm import ChatMessage


class TranscriptStoreProtocol(ABC):
    """Append-only, per-session, tenant-scoped message log."""

    @abstractmethod
    async def load(
        self, session_id: str, org_id: str, since_seq: int | None = None
    ) -> list[ChatMessage]:
        """Messages of the session in order, optionally starting after ``since_seq``."""

    @abstractmethod
    async def latest_seq(self, session_id: str, org_id: str) -> int | None:
        """The sequence number of the session's latest message, or ``None`` when empty."""

    async def head(self, session_id: str, org_id: str) -> str | None:
        """What identifies the session's latest message, ``None`` when there is none.

        Another one whenever the log changed, also when it was cut and then grew back to the same
        length: a process compares it to know whether its copy of the conversation is current.
        """
        seq = await self.latest_seq(session_id, org_id)
        return None if seq is None else str(seq)

    @abstractmethod
    async def append(self, session_id: str, org_id: str, messages: Sequence[ChatMessage]) -> None:
        """Append ``messages`` after the session's current last message."""

    @abstractmethod
    async def copy_prefix(
        self,
        source_session_id: str,
        target_session_id: str,
        org_id: str,
        user_turns: int | None = None,
    ) -> int:
        """Copy the first ``user_turns`` user turns (all when ``None``) into another session.

        The turns are the conversation's, which the log may hold more or fewer of: each logged
        message says its own (``ChatMessage.turn``).

        Returns the number of messages copied. Used by fork so the child's next model
        request carries the parent's full tool context.
        """

    @abstractmethod
    async def truncate_to_turn(self, session_id: str, org_id: str, user_turns: int) -> int:
        """Truncate the session transcript to the first ``user_turns`` user turns, found as in
        ``copy_prefix``.

        Returns the number of messages remaining.
        """

    @abstractmethod
    async def delete(self, session_id: str, org_id: str) -> None:
        """Drop the session's transcript."""
