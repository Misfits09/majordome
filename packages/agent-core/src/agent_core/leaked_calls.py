"""Tool calls a model wrote as plain text instead of making them.

Some models (DeepSeek's DSML format, older ``<tool_call>`` tags) sometimes emit their native
tool-call syntax in the message text when the provider's parser does not turn it into a
structured call. Nothing runs, the reply looks like an answer, and a person is shown markup.
The orchestrator uses this module to notice it, keep the markup off the live stream, and ask
the model to make the call properly.
"""

from __future__ import annotations

import re

# DeepSeek writes its delimiters with a fullwidth bar and a lower-block "word joiner".
_BAR = "\uff5c"
_JOIN = "\u2581"

# Delimiters no one writes by hand: any of them is a leak.
_DELIMITERS: tuple[str, ...] = (
    f"<{_BAR}DSML{_BAR}",
    "<|DSML|",
    f"<{_BAR}tool{_JOIN}calls{_JOIN}begin{_BAR}",
    f"<{_BAR}tool_calls_begin{_BAR}",
)
# Tags people also write about: a leak only when a call follows.
_TAGS: tuple[str, ...] = ("<function_calls", "<tool_calls", "<tool_call", "<invoke name=")
# Every one starts with "<", which is what lets the stream filter hold back only a short tail.
LEAK_MARKERS: tuple[str, ...] = _DELIMITERS + _TAGS

# A call: the tag, then JSON, another tag, or a tool's name on a line of its own.
_CALL = re.compile(
    r"<(?:(?:function_calls|tool_calls?)(?:\s[^<>]*)?>\s*(?:[{\[<]|[\w.-]+[ \t]*[\n<])"
    r'|invoke name="[^"<>\n]+"\s*>)'
)
# What may still become one, once more of the stream is in.
_CALL_SO_FAR = re.compile(
    r"<(?:(?:function_calls|tool_calls?)(?:(?:\s[^<>]*)?(?:>\s*(?:[\w.-]+[ \t]*)?)?)?"
    r'|invoke name=(?:"[^"<>\n]*(?:"\s*)?)?)'
)
_SO_FAR_CHARS = 200
_FENCES = ("```", "~~~")


def _in_code(before: str) -> bool:
    """Whether text following ``before`` is inside a code fence or an inline code span."""
    *lines, last = before.split("\n")
    if sum(line.lstrip().startswith(_FENCES) for line in lines) % 2:
        return True
    return last.lstrip().startswith(_FENCES) or len(re.findall("`+", last)) % 2 == 1


def _verdict(tail: str) -> bool | None:
    """Whether ``tail``, which starts with a marker, is a leaked call; ``None``: not known yet."""
    if tail.startswith(_DELIMITERS) or _CALL.match(tail):
        return True
    return None if len(tail) < _SO_FAR_CHARS and _CALL_SO_FAR.fullmatch(tail) else False


def _first_call(text: str) -> int | None:
    """Where the first call written as text starts, outside code."""
    start = text.find("<")
    while start != -1:
        tail = text[start:]
        if tail.startswith(LEAK_MARKERS) and _verdict(tail) and not _in_code(text[:start]):
            return start
        start = text.find("<", start + 1)
    return None


# What some providers leave in the text after turning a DSML call into a structured one: the
# tail of a parameter tag cut anywhere before its name, e.g. `path" string="true">/workspace`,
# `name="path" string="true">...` or `parameter name="body" string="true">...`. It has no
# "<", so it is recognised by its shape, and only at the start of a reply.
_REMNANT = re.compile(
    r'^\s*(?:\S*parameter\s+)?(?:name)?=?"?[A-Za-z_][\w.-]{0,63}"\s*string="(?:true|false)">'
)
# How much of a reply's start is held back until it is known not to be a remnant.
_REMNANT_HEAD = 80

MAX_LEAK_RETRIES = 2

LEAK_NOTICE = (
    "Your last reply wrote tool calls as text (markup such as a DSML block or <tool_call>), so "
    "nothing ran and it was discarded. Make each call through the function-calling interface "
    "with the parameter names from its definition, or answer in plain text. Do not write call "
    "markup."
)

LEAK_GIVE_UP = (
    "The model wrote a tool call as text instead of making it, more than once, so nothing "
    "ran. Please try again, or choose another model for this agent."
)


def contains_leaked_calls(text: str) -> bool:
    return bool(_REMNANT.match(text)) or _first_call(text) is not None


def strip_leaked_calls(text: str) -> str:
    """The text before the first marker (what the model said before the markup)."""
    if _REMNANT.match(text):
        return ""
    return text[: _first_call(text)].strip()


class LeakFilter:
    """Passes streamed text through, withholding anything that is or may become call markup.

    ``feed`` returns what is safe to show now. A tail that could still turn into a call (a lone
    ``<``, the start of a DSML tag, a tag whose call has not arrived) is held until the next
    piece settles it; once a call is seen the rest of the reply is withheld. ``finish`` releases
    a held tail that never became one.
    """

    def __init__(self) -> None:
        self._pending = ""
        self._leaking = False
        # What was let through so far: whether a marker is inside code depends on it.
        self._shown = ""
        # The start of the reply, held until it is long enough to rule out a remnant.
        self._head: str | None = ""

    def feed(self, delta: str) -> str:
        if self._leaking:
            return ""
        if self._head is not None:
            self._head += delta
            if len(self._head) < _REMNANT_HEAD and "\n" not in self._head:
                return ""
            delta, self._head = self._head, None
            if _REMNANT.match(delta):
                self._leaking = True
                return ""
        text = self._pending + delta
        self._pending = ""
        safe = text[: self._hold_from(text)]
        self._shown += safe
        return safe

    def _hold_from(self, text: str) -> int:
        """Where what must not be shown (yet) starts in ``text``."""
        start = text.find("<")
        while start != -1:
            tail = text[start:]
            complete = tail.startswith(LEAK_MARKERS)
            if complete or any(marker.startswith(tail) for marker in LEAK_MARKERS):
                verdict = _verdict(tail) if complete else None
                if verdict is not False and not _in_code(self._shown + text[:start]):
                    if verdict:
                        self._leaking = True
                    else:
                        self._pending = tail
                    return start
            start = text.find("<", start + 1)
        return len(text)

    def finish(self) -> str:
        if self._head is not None:
            head, self._head = self._head, None
            if _REMNANT.match(head):
                self._leaking = True
            return "" if self._leaking else self.feed(head) + self.finish()
        held, self._pending = self._pending, ""
        return "" if self._leaking else held
