"""The conversations this process keeps, and their durable log.

The log is the source of truth: a conversation in memory is a bounded cache, read again when the
log is not as this process left it (``conversation_log``).
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
import uuid
from collections import OrderedDict
from collections.abc import Callable

from agent_core.argument_redaction import Redact, redacted_for_checkpoint, redacted_for_storage
from agent_core.context import CompactionResult, current_execution_ctx
from agent_core.conversation_log import (
    ConversationUnavailableError,
    LogState,
    load_conversation,
    log_state,
)
from agent_core.notes import without_engine_notes
from agent_core.transcript import RecordingList, repair_tool_pairs
from agent_core.turn_context import load_reasoning
from specifications.interfaces.compaction import CompactionCheckpoint, CompactionStoreProtocol
from specifications.interfaces.llm import ChatMessage
from specifications.interfaces.transcript import TranscriptStoreProtocol

logger = logging.getLogger(__name__)


def _redactions() -> tuple[Redact | None, Redact | None]:
    """How the turn redacts what it stores: tool arguments, and the model's prose."""
    ctx = current_execution_ctx.get()
    if ctx is None:
        return None, None
    return ctx.callbacks.redact_tool_output, ctx.callbacks.redact_prose


class ConversationCache:
    """Reads, writes and forgets sessions' conversations."""

    def __init__(
        self,
        transcript_store: TranscriptStoreProtocol | None,
        compaction_store: CompactionStoreProtocol | None,
        *,
        is_busy: Callable[[str], bool],
        evicted: Callable[[str], object],
    ) -> None:
        self.transcript_store = transcript_store
        self.compaction_store = compaction_store
        self.max_sessions: int = int(os.getenv("MAJORDOME_MAX_CACHED_SESSIONS", "256") or 256)
        self._is_busy = is_busy
        self._evicted = evicted
        self.resident: OrderedDict[str, list[ChatMessage]] = OrderedDict()
        # What the log held when this process last wrote it.
        self._log_states: dict[str, LogState] = {}

    async def of(self, session_id: str, org_id: str) -> list[ChatMessage]:
        """The live conversation of a session, read from the durable log unless this process's
        copy is what the log still holds."""
        resident = self.resident.get(session_id)
        store, compactions = self.transcript_store, self.compaction_store
        loaded: list[ChatMessage] = []
        if resident is not None:
            self.resident.move_to_end(session_id)
            if store is None:
                return resident
            state = await log_state(store, compactions, session_id, org_id)
            if state == self._log_states.get(session_id):
                return resident
            # Another replica ran a turn, or the log was rewritten: this copy is out of date.
            await self.flush(session_id, org_id, resident)
        if store is not None:
            loaded = await load_conversation(store, compactions, session_id, org_id)
        # Older versions stored control notices as mid-history system messages; they must not
        # reach a provider again (see notes.py).
        repaired = repair_tool_pairs(without_engine_notes(loaded))
        load_reasoning(repaired)
        conversation = RecordingList(repaired)
        if store is not None:
            # Written with the turn's own messages, once it is sure to be this process's: the call
            # may be another replica's, whose result is still to come.
            existing_ids = {m.tool_call_id for m in loaded if m.role == "tool"}
            conversation.restore_pending(
                [m for m in repaired if m.role == "tool" and m.tool_call_id not in existing_ids]
            )
            self._log_states[session_id] = await log_state(store, compactions, session_id, org_id)
        self.resident[session_id] = conversation
        return conversation

    async def reread(
        self, session_id: str, org_id: str, conversation: list[ChatMessage]
    ) -> list[ChatMessage]:
        """The conversation as the log holds it, where secrets are redacted, once all of it is
        written there."""
        await self.flush(session_id, org_id, conversation)
        if isinstance(conversation, RecordingList) and conversation.pending:
            raise ConversationUnavailableError
        if self.transcript_store is None:
            return conversation
        self.resident.pop(session_id, None)
        return await self.of(session_id, org_id)

    async def settle(self, session_id: str, org_id: str, conversation: list[ChatMessage]) -> None:
        """Write what is left of a turn's conversation, note the log as this process left it, and
        make room for others."""
        await self._settle(session_id, org_id, conversation)
        self._evict_idle()

    async def _settle(self, session_id: str, org_id: str, conversation: list[ChatMessage]) -> None:
        if not await self.flush(session_id, org_id, conversation):
            self.forget(session_id)
            return
        if self.transcript_store is None:
            return
        try:
            self._log_states[session_id] = await log_state(
                self.transcript_store, self.compaction_store, session_id, org_id
            )
        except ConversationUnavailableError:
            self._log_states.pop(session_id, None)  # the next turn reads the log again

    def forget(self, session_id: str) -> None:
        self.resident.pop(session_id, None)
        self._log_states.pop(session_id, None)

    async def flush(self, session_id: str, org_id: str, conversation: list[ChatMessage]) -> bool:
        """Persist messages appended since the last flush; failures are retried next time.
        ``False`` when the turn is no longer this process's, which then writes nothing."""
        if self.transcript_store is None or not isinstance(conversation, RecordingList):
            return True
        pending = conversation.take_pending()
        if not pending:
            return True
        ctx = current_execution_ctx.get()
        redact, redact_prose = _redactions()
        try:
            if ctx is not None and ctx.session_id == session_id and ctx.callbacks.holds is not None:
                if not await ctx.callbacks.holds():
                    return False
            await self.transcript_store.append(
                session_id,
                org_id,
                [redacted_for_storage(message, redact, redact_prose) for message in pending],
            )
        except Exception:
            logger.exception("Transcript flush failed for session %s", session_id)
            conversation.restore_pending(pending)
        except asyncio.CancelledError:
            # A Stop in the middle: the turn's last write takes them up again.
            conversation.restore_pending(pending)
            raise
        return True

    async def write_ahead(
        self,
        session_id: str,
        org_id: str,
        conversation: list[ChatMessage],
        result: ChatMessage | None,
    ) -> None:
        """Write a step's calls before they run (``None``), and each result as it arrives: a
        server that stops in between leaves a log that says which calls had begun."""
        if self.transcript_store is None or not isinstance(conversation, RecordingList):
            return
        await self.flush(session_id, org_id, conversation)
        if result is None or conversation.pending:
            return  # the calls themselves could not be written: a result alone is no use
        ahead = RecordingList()
        ahead.append(result)
        await self.flush(session_id, org_id, ahead)
        if not ahead.pending:
            conversation.written_ahead(result)

    async def record_checkpoint(
        self,
        session_id: str,
        org_id: str,
        result: CompactionResult,
        conversation: list[ChatMessage],
    ) -> None:
        """Keep the compacted conversation as it is sent from now on: whoever reads the log next
        (another replica, a restart) continues the same request."""
        if self.transcript_store is None or self.compaction_store is None:
            return
        if isinstance(conversation, RecordingList) and conversation.pending:
            return  # the log lacks the latest messages: a checkpoint past its end would hide them
        redact, redact_prose = _redactions()
        summary = redacted_for_checkpoint(
            ChatMessage(role="user", content=result.summary), None, redact_prose
        ).content
        try:
            latest_seq = await self.transcript_store.latest_seq(session_id, org_id)
            await self.compaction_store.record_compaction(
                CompactionCheckpoint(
                    id=f"cmp_{uuid.uuid4().hex[:24]}",
                    session_id=session_id,
                    org_id=org_id,
                    boundary_seq=latest_seq or 0,
                    summary=summary,
                    summary_status=result.summary_status or "legacy",
                    compacted_messages=[
                        redacted_for_checkpoint(message, redact, redact_prose)
                        for message in result.kept
                    ],
                    tokens_before=result.tokens_before,
                    tokens_after=result.tokens_after,
                    created_at=int(time.time()),
                )
            )
        except Exception:
            logger.exception("Failed to record compaction checkpoint for %s", session_id)

    def _evict_idle(self) -> None:
        """Drop least-recently-used conversations beyond the cache bound.

        Only with a durable store (otherwise eviction would lose the conversation) and
        never a session with a running turn or unflushed messages.
        """
        if self.transcript_store is None:
            return
        for session_id in list(self.resident):
            if len(self.resident) <= self.max_sessions:
                break
            conversation = self.resident[session_id]
            unwritten = isinstance(conversation, RecordingList) and conversation.pending
            if unwritten or self._is_busy(session_id):
                continue
            self.forget(session_id)
            self._evicted(session_id)
