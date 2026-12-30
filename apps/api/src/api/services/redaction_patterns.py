"""Running an organization's own redaction expressions without letting one stall the API.

They run on every output, on the event loop, over text an outsider may have written. RE2 takes a
time proportional to the text whatever the expression, where Python's engine can take hours
over ``(a+)+$``. What RE2 cannot express (look-around, back-references) is refused when it is
saved; one stored earlier still runs, on an engine with a time limit. So does any expression over
the few texts RE2 would read otherwise than Python did.
"""

from __future__ import annotations

import logging
import re
import sys
from collections.abc import Callable, Iterator, Mapping
from functools import lru_cache
from typing import Any, Protocol

import re2  # type: ignore[import-untyped]
import regex  # type: ignore[import-untyped]

logger = logging.getLogger(__name__)
TIMEOUT_SECONDS = 0.2
# A harmless expression may need this for a long text.
TIMEOUT_SECONDS_PER_CHARACTER = 1e-6
WITHHELD = "[withheld: one of the organization's redaction patterns took too long on this text]"

_OPTIONS = re2.Options()
_OPTIONS.log_errors = False


class Pattern(Protocol):
    """What redaction uses of a compiled expression."""

    def sub(self, repl: Callable[[re.Match[str]], str], string: str) -> str: ...

    def finditer(self, string: str) -> Iterator[re.Match[str]]: ...


def _time_for(text: str) -> float:
    return TIMEOUT_SECONDS + len(text) * TIMEOUT_SECONDS_PER_CHARACTER


class _TimedPattern:
    """An expression RE2 cannot run. A text it takes too long over is withheld, not let through."""

    def __init__(self, source: str) -> None:
        self._source = source
        # Under these flags the source is not what ``_translated`` reads.
        is_plain = not re.search(r"\(\?[a-zA-Z]*[aLx]", source)
        self._pattern = regex.compile(_translated(source, _FOR_REGEX) if is_plain else source)

    def sub(self, repl: Callable[[re.Match[str]], str], string: str) -> str:
        try:
            return str(self._pattern.sub(repl, string, timeout=_time_for(string)))
        except TimeoutError:
            logger.warning("Redaction pattern %r took too long; rewrite it.", self._source)
            return WITHHELD

    def finditer(self, string: str) -> Iterator[re.Match[str]]:
        try:
            return iter(list(self._pattern.finditer(string, timeout=_time_for(string))))
        except TimeoutError:
            return iter(())


class _LinearPattern:
    """An expression RE2 runs, but for the texts it reads otherwise than Python: its ``\\b`` knows
    ASCII words only, and it takes no text with half a surrogate pair."""

    def __init__(self, source: str) -> None:
        self._linear = _linear(source)
        self._timed = _TimedPattern(source)
        self._is_ascii_only = re.search(r"\\[bB]", source) is not None

    def _for(self, string: str) -> Any:
        if string.isascii():
            return self._linear
        if self._is_ascii_only or _SURROGATE.search(string):
            return self._timed
        return self._linear

    def sub(self, repl: Callable[[re.Match[str]], str], string: str) -> str:
        return str(self._for(string).sub(repl, string))

    def finditer(self, string: str) -> Iterator[re.Match[str]]:
        return self._for(string).finditer(string)  # type: ignore[no-any-return]


_SURROGATE = re.compile("[\ud800-\udfff]")
_WORD = r"\p{L}\p{N}_"
# What ``str.isspace`` accepts, and all the rest.
_SPACE = (
    r"\t-\r\x1c-\x20\x85\xa0" "\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000"
)  # fmt: skip
_NOT_SPACE = (
    r"\x00-\x08\x0e-\x1b\x21-\x7f" "\x80-\x84\x86-\x9f\xa1-\u167f\u1681-\u1fff\u200b-\u2027"
    "\u202a-\u202e\u2030-\u205e\u2060-\u2fff\u3001-\U0010ffff"
)  # fmt: skip


@lru_cache(maxsize=1)
def _not_word() -> str:
    """The members of ``\\W``, for a class that holds it among others."""
    ranges: list[list[int]] = []
    for code in range(sys.maxunicode + 1):
        char = chr(code)
        if char.isalnum() or char == "_":
            continue
        if ranges and ranges[-1][1] == code - 1:
            ranges[-1][1] = code
        else:
            ranges.append([code, code])
    return "".join("-".join(_literal(code) for code in ends) for ends in ranges)


def _literal(code: int) -> str:
    return f"\\x{code:02x}" if code < 0x80 else chr(code)


# The meaning Python gives each token: letters, digits and spaces of every alphabet, and ``$``
# also before a last line break.
_ANYWHERE = {r"\d": r"\p{Nd}", r"\D": r"\P{Nd}"}
_IN_CLASS = {
    **_ANYWHERE,
    r"\w": _WORD,
    r"\s": _SPACE,
    r"\S": _NOT_SPACE,
    r"\b": r"\x08",
    # ``[[:alpha:]]`` names a class for the other engines.
    "[": r"\[",
}
_OUTSIDE = {
    **_ANYWHERE,
    r"\w": f"[{_WORD}]",
    r"\W": f"[^{_WORD}]",
    r"\s": f"[{_SPACE}]",
    r"\S": f"[^{_SPACE}]",
}
_FOR_RE2 = {r"\Z": r"\z", "$": r"(?:\n?\z)"}
_FOR_REGEX = {
    r"\b": f"(?:(?<=[{_WORD}])(?![{_WORD}])|(?<![{_WORD}])(?=[{_WORD}]))",
    r"\B": f"(?:(?<=[{_WORD}])(?=[{_WORD}])|(?<![{_WORD}])(?![{_WORD}]))",
}


def _translated(source: str, engine: Mapping[str, str]) -> str:
    """``source`` written so that ``engine`` gives it the meaning it has in Python."""
    outside = {**_OUTSIDE, **engine}
    out: list[str] = []
    in_class = False
    at = 0
    while at < len(source):
        token = source[at : at + 2] if source[at] == "\\" else source[at]
        at += len(token)
        if in_class:
            in_class = token != "]"
            out.append(_not_word() if token == r"\W" else _IN_CLASS.get(token, token))
        elif token == "[":
            in_class = True
            # A bracket right after the opening one is a member of the class.
            lead = re.compile(r"\^?\]?").match(source, at)
            token += lead.group(0) if lead else ""
            at += len(token) - 1
            out.append(token)
        elif token == "{" and (upto := re.compile(r",(\d*)\}").match(source, at)):
            at = upto.end()
            out.append(f"{{0,{upto[1]}}}")
        else:
            out.append(outside.get(token, token))
    return "".join(out)


def _linear(source: str) -> Any:
    re.compile(source)
    engine = dict(_FOR_RE2)
    if re.search(r"\(\?[aiLsux]*m", source):
        del engine["$"]
    return re2.compile(_translated(source, engine), _OPTIONS)


@lru_cache(maxsize=512)
def compile_pattern(source: str) -> Pattern | None:
    """``source`` ready to run, or ``None`` when it is not a valid expression."""
    try:
        return _LinearPattern(source)
    except (re.error, re2.error, regex.error, UnicodeEncodeError):
        pass
    try:
        return _TimedPattern(source)
    except regex.error as err:
        logger.warning("Ignoring invalid org redaction pattern %r: %s", source, err)
        return None


def pattern_error(source: str) -> str | None:
    """Why ``source`` cannot be saved as a redaction pattern, if it cannot."""
    try:
        re.compile(source)
    except re.error as err:
        return f"'{source}' is not a valid regular expression: {err}"
    try:
        found = _linear(source).search("")
    except (re2.error, UnicodeEncodeError) as err:
        reason = err.args[0].decode() if err.args and isinstance(err.args[0], bytes) else str(err)
        return (
            f"'{source}' uses something redaction does not run, because it could take unbounded "
            f"time (look-around, a back-reference, a repeat over 1000): {reason}"
        )
    return f"'{source}' matches an empty text; it would mark every position" if found else None
