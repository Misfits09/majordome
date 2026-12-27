"""Ranking tools and skills against what the agent asks for, word by word.

An agent looks for a capability in its own words ("undo changes", "ci logs"), which no name or
description holds as one string.
"""

from __future__ import annotations

import re
from collections.abc import Sequence

_WORD = re.compile(r"[a-z0-9]+")
# Words that say nothing about which tool is meant ("change" is in too many names and texts).
_IGNORED = frozenset(
    "a an and are can change changes do for from how i in is it me my of on or some that the "
    "this to use with you".split()
)
# A word the agent may use, and those the catalogue uses for it.
_SYNONYMS: dict[str, tuple[str, ...]] = {
    "ci": ("action", "check"),
    "delete": ("remove", "forget"),
    "find": ("search", "grep"),
    "mr": ("merge",),
    "pr": ("pull",),
    "rollback": ("revert", "restore"),
    "run": ("start",),
    "undo": ("revert", "restore", "rollback"),
}


def _stem(word: str) -> str:
    if len(word) > 5 and word.endswith("ing"):
        word = word[:-3]
        return word[:-1] if word[-1] == word[-2] else word
    return word[:-1] if len(word) > 2 and word.endswith("s") else word


def _words(text: str) -> set[str]:
    return {_stem(word) for word in _WORD.findall(text.lower())}


def ranked(
    entries: Sequence[tuple[str, str]], query: str, preferred: frozenset[str] = frozenset()
) -> list[str]:
    """The names of the ``(name, description)`` entries that answer ``query``, best first: those
    matching the most of its words, then a word of the name over one of the description, then
    ``preferred`` ones."""
    asked = [_stem(w) for w in _WORD.findall(query.lower()) if w not in _IGNORED]
    needle = query.strip().lower()
    scored: list[tuple[int, int, bool, str]] = []
    for name, description in entries:
        in_name, in_text = _words(name), _words(description)
        matched = score = 0
        for word in asked:
            forms = {word, *map(_stem, _SYNONYMS.get(word, ()))}
            points = 3 if forms & in_name else 1 if forms & in_text else 0
            matched += points > 0
            score += points
        if needle and needle in name.lower():
            matched, score = max(matched, 1), score + 5
        if matched:
            scored.append((-matched, -score, name not in preferred, name))
    return [name for *_, name in sorted(scored)]
