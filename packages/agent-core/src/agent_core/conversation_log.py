"""Reading a session's conversation from its durable log, and telling whether a copy is current.

Any replica may run the next turn of a session, and a rewind rewrites the log. The copy a process
keeps in memory is only good while the log is as this process left it.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable

from specifications.interfaces.compaction import CompactionStoreProtocol
from specifications.interfaces.llm import ChatMessage
from specifications.interfaces.transcript import TranscriptStoreProtocol

logger = logging.getLogger(__name__)

READ_ATTEMPTS = 3
RETRY_SECONDS = 0.5

# The log's latest message and latest compaction.
LogState = tuple[str | None, str | None]


class ConversationUnavailableError(RuntimeError):
    """The log could not be read: a turn run without it would have forgotten the session."""

    def __init__(self) -> None:
        super().__init__(
            "The conversation could not be read from the database, so the agent did not start "
            "without it. Nothing is lost: send your message again in a moment."
        )


async def _read[T](what: str, session_id: str, read: Callable[[], Awaitable[T]]) -> T:
    for attempt in range(1, READ_ATTEMPTS + 1):
        try:
            return await read()
        except Exception as err:
            if attempt == READ_ATTEMPTS:
                logger.exception("Could not read %s of session %s", what, session_id)
                raise ConversationUnavailableError from err
            logger.warning("Reading %s of %s failed, trying again: %s", what, session_id, err)
            await asyncio.sleep(RETRY_SECONDS * attempt)
    raise AssertionError("unreachable")


async def log_state(
    transcripts: TranscriptStoreProtocol,
    compactions: CompactionStoreProtocol | None,
    session_id: str,
    org_id: str,
) -> LogState:
    """What identifies the log's present content."""

    async def read() -> LogState:
        latest = (
            await compactions.get_latest_compaction(session_id, org_id) if compactions else None
        )
        return await transcripts.head(session_id, org_id), latest.id if latest else None

    return await _read("the log's state", session_id, read)


async def load_conversation(
    transcripts: TranscriptStoreProtocol,
    compactions: CompactionStoreProtocol | None,
    session_id: str,
    org_id: str,
) -> list[ChatMessage]:
    """The conversation as the model last saw it: from its latest compaction on."""

    async def read() -> list[ChatMessage]:
        latest = (
            await compactions.get_latest_compaction(session_id, org_id) if compactions else None
        )
        if latest is None:
            return await transcripts.load(session_id, org_id)
        tail = await transcripts.load(session_id, org_id, since_seq=latest.boundary_seq)
        return [*latest.compacted_messages, *tail]

    return await _read("the conversation", session_id, read)
