"""What the assistant remembers for speed only: bounded in number, and in age when it can change."""

from __future__ import annotations

from collections import OrderedDict
from collections.abc import Callable, Iterator, MutableMapping
from typing import TypeVar

K = TypeVar("K")
V = TypeVar("V")

# A person renamed or restricted in Slack is seen as such after this long at most.
PROFILE_TTL_SECONDS = 600.0
MAX_ENTRIES = 5000


class BoundedCache(MutableMapping[K, V]):
    """A dict that forgets its least recently written entries past ``max_entries``, and every
    entry after ``ttl_seconds`` (``None``: only the bound applies)."""

    def __init__(
        self,
        clock: Callable[[], float],
        *,
        ttl_seconds: float | None = None,
        max_entries: int = MAX_ENTRIES,
    ) -> None:
        self._clock = clock
        self._ttl = ttl_seconds
        self._max = max_entries
        self._entries: OrderedDict[K, tuple[V, float]] = OrderedDict()

    def __getitem__(self, key: K) -> V:
        value, written_at = self._entries[key]
        if self._ttl is not None and self._clock() - written_at >= self._ttl:
            del self._entries[key]
            raise KeyError(key)
        return value

    def __setitem__(self, key: K, value: V) -> None:
        self._entries.pop(key, None)
        self._entries[key] = (value, self._clock())
        while len(self._entries) > self._max:
            self._entries.popitem(last=False)

    def __delitem__(self, key: K) -> None:
        del self._entries[key]

    def __iter__(self) -> Iterator[K]:
        return iter(list(self._entries))

    def __len__(self) -> int:
        return len(self._entries)
