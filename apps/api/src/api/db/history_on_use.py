"""A session record that reads its conversation when something uses it.

Most changes to a session (a title, a permission mode, who it is shared with) never look at the
conversation, which can run to megabytes. ``mutate_session`` gives its callback such a record, so
that reading and writing the conversation is the price of using it.
"""

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import fields

from specifications.interfaces.llm import ChatMessage
from specifications.interfaces.session import SessionRecord

_HISTORY = "conversation_history"


class _HistoryOnUse(SessionRecord):
    """``history_read`` says whether the conversation was used, so must be written back."""

    _read: Callable[[], list[ChatMessage]] | None = None

    def __getattribute__(self, name: str) -> object:
        if name == _HISTORY and not self.history_read:
            if self._read is None:
                raise RuntimeError(
                    "The conversation of this session was not read: use it inside "
                    "mutate_session's callback, or read the session with its history."
                )
            self.conversation_history = self._read()
        return super().__getattribute__(name)

    def __setattr__(self, name: str, value: object) -> None:
        super().__setattr__(name, value)
        if name == _HISTORY:
            super().__setattr__("history_read", True)


@contextmanager
def reading_on_use(
    light: SessionRecord, read: Callable[[], list[ChatMessage]]
) -> Iterator[SessionRecord]:
    """``light`` with its conversation read by ``read`` at its first use, within the block only."""
    record = _HistoryOnUse(**{f.name: getattr(light, f.name) for f in fields(SessionRecord)})
    record._read = read
    try:
        yield record
    finally:
        record._read = None
