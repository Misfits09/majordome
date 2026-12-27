"""Transcript helpers: change tracking, tool-call pairing repair, turn slicing."""

from __future__ import annotations

from collections.abc import Iterable, Sequence

from specifications.interfaces.llm import ChatMessage, is_reminder

INTERRUPTED_TOOL_RESULT = (
    "The tool did not return a result because the turn was interrupted before it finished."
)


class RecordingList(list[ChatMessage]):
    """A conversation that remembers which messages were appended since the last flush.

    Only ``append`` is recorded. Context compaction rewrites the *in-memory* window with
    ``del``/``extend``; that must not be mistaken for new conversation, because the durable
    log always keeps the full, uncompacted transcript.
    """

    def __init__(self, items: Iterable[ChatMessage] = ()) -> None:
        super().__init__(items)
        self.pending: list[ChatMessage] = []
        self._written: list[ChatMessage] = []
        # What the last request sent with it (model, system prompt, tools), as a digest.
        self.sent_with: str | None = None

    def append(self, item: ChatMessage) -> None:
        super().append(item)
        if any(item is written for written in self._written):
            self._written = [written for written in self._written if written is not item]
            return
        self.pending.append(item)

    def written_ahead(self, item: ChatMessage) -> None:
        """``item`` is in the durable log already, before it joins the conversation."""
        self._written.append(item)

    def take_pending(self) -> list[ChatMessage]:
        taken, self.pending = self.pending, []
        return taken

    def restore_pending(self, items: list[ChatMessage]) -> None:
        """Re-queue messages whose flush failed so the next flush retries them."""
        self.pending = [*items, *self.pending]


def _call_ids(message: ChatMessage) -> list[str]:
    return [str(call.get("id")) for call in (message.tool_calls or []) if call.get("id")]


def repair_tool_pairs(messages: Iterable[ChatMessage]) -> list[ChatMessage]:
    """Return a transcript every provider will accept.

    Providers reject an assistant message whose ``tool_calls`` lack matching ``tool``
    results, and a ``tool`` message that matches no preceding call. Both appear after a
    crash, a cancel mid-batch, or compaction that cuts between a call and its result.
    Missing results get an explicit "interrupted" placeholder; orphan results are dropped.
    """
    source = list(messages)
    repaired: list[ChatMessage] = []
    index = 0
    while index < len(source):
        message = source[index]
        if message.role == "tool":
            index += 1  # orphan result: its call was never recorded before it
            continue
        repaired.append(message)
        index += 1
        if message.role != "assistant" or not message.tool_calls:
            continue
        wanted = _call_ids(message)
        answered: dict[str, ChatMessage] = {}
        while index < len(source) and source[index].role == "tool":
            result = source[index]
            if result.tool_call_id in wanted and result.tool_call_id not in answered:
                answered[str(result.tool_call_id)] = result
            index += 1
        for call_id in wanted:
            repaired.append(
                answered.get(call_id)
                or ChatMessage(role="tool", content=INTERRUPTED_TOOL_RESULT, tool_call_id=call_id)
            )
    return repaired


def turn_boundary(messages: Sequence[ChatMessage], user_turns: int) -> int:
    """Where the first message of a turn after ``user_turns`` stands in the model's log (its
    length when there is none).

    Each message says which turn it was logged for: a turn refused before it reached the model
    left none, a turn that ran twice left two, and neither shifts the others. A message logged by
    an older version has no number and counts as one more turn, unless the platform wrote it.
    """
    turn = 0
    for position, message in enumerate(messages):
        if message.role != "user":
            continue
        if message.turn is not None:
            turn = message.turn
        elif not is_reminder(message):
            turn += 1
        if turn > user_turns:
            return position
    return len(messages)


def slice_user_turns(messages: Iterable[ChatMessage], user_turns: int | None) -> list[ChatMessage]:
    """The messages of the first ``user_turns`` turns (all of them when ``None``)."""
    source = list(messages)
    return source if user_turns is None else source[: turn_boundary(source, user_turns)]
