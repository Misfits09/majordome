"""Deterministic head/tail clamping that keeps tool output inside the model's budget.

Long output keeps its head (command start-up, file header) and its tail (stack traces, test
summaries) and says exactly what was hidden, so the agent can ask for it. The byte cap holds
whatever the shape of the output: a few minified lines are trimmed as surely as many short ones.

While a tool call runs, every cut is remembered (``capturing_cuts``), so the output kept for the
session is the whole one and not the excerpt the tool made of it.
"""

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar

DEFAULT_MAX_LINES = 400
DEFAULT_MAX_BYTES = 25_000
HEAD_LINES = 80
TAIL_LINES = 200
# A single line longer than this is cut: minified code or a data blob is unreadable anyway.
MAX_LINE_CHARS = 2_000
# Their result is already a window of whole lines within the budget, with a footer that names it:
# cutting it again hides lines the footer says were shown.
WINDOWED_TOOLS = frozenset({"file_read", "read_file"})
DEFAULT_HINT = "narrow the command (grep, head, tail, sed -n) to see them"


# What one call may hold of its uncut output: twice the largest saved file, in characters.
MAX_CAPTURED_CHARS = 8 * 1024 * 1024


class Cuts:
    """The (shown, full) texts of what was clamped during one tool call."""

    def __init__(self) -> None:
        self._pairs: list[tuple[str, str]] = []
        self._held = 0

    def add(self, shown: str, full: str) -> None:
        if self._held + len(full) <= MAX_CAPTURED_CHARS:
            self._pairs.append((shown, full))
            self._held += len(full)

    def restore(self, output: str) -> str | None:
        """``output`` with what was cut from it put back; ``None`` when nothing of it was."""
        full = output
        # Outermost first (a clamp of a clamp), each at its last place (siblings in order).
        for shown, whole in reversed(self._pairs):
            head, found, tail = full.rpartition(shown)
            if found:
                full = head + whole + tail
        return None if full == output else full


_cuts: ContextVar[Cuts | None] = ContextVar("clamped_output", default=None)


@contextmanager
def capturing_cuts() -> Iterator[Cuts]:
    cuts = Cuts()
    token = _cuts.set(cuts)
    try:
        yield cuts
    finally:
        _cuts.reset(token)


def remember_cut(shown: str, full: str) -> None:
    """Note that ``shown`` stands for ``full``, so the output kept for the session is whole."""
    if (cuts := _cuts.get()) is not None and shown != full:
        cuts.add(shown, full)


def trim_long_lines(lines: list[str]) -> list[str]:
    trimmed: list[str] = []
    for line in lines:
        body = line.rstrip("\n")
        if len(body) > MAX_LINE_CHARS:
            ending = "\n" if line.endswith("\n") else ""
            body = f"{body[:MAX_LINE_CHARS]}… [line cut: {len(body):,} characters]"
            line = body + ending
        trimmed.append(line)
    return trimmed


def _byte_cap(text: str, max_bytes: int) -> str:
    """Head and tail of ``text`` within ``max_bytes`` (UTF-8), with what was dropped in between."""
    data = text.encode("utf-8")
    if len(data) <= max_bytes:
        return text
    head = data[: max_bytes * 3 // 10].decode("utf-8", errors="ignore")
    tail = data[-(max_bytes * 6 // 10) :].decode("utf-8", errors="ignore")
    hidden = len(data) - len(head.encode()) - len(tail.encode())
    return f"{head}\n\n... [{hidden:,} bytes hidden to fit the output budget] ...\n\n{tail}"


def clamp_output(
    text: str,
    max_lines: int = DEFAULT_MAX_LINES,
    max_bytes: int = DEFAULT_MAX_BYTES,
    head_lines: int = HEAD_LINES,
    tail_lines: int = TAIL_LINES,
    *,
    hint: str = DEFAULT_HINT,
) -> str:
    """``text`` within ``max_lines`` lines and ``max_bytes`` bytes, naming what it hid."""
    if not text:
        return text
    lines = text.splitlines(keepends=True)
    if len(lines) <= max_lines and len(text.encode("utf-8")) <= max_bytes:
        return text
    clamped = _clamped(lines, max_lines, max_bytes, head_lines, tail_lines, hint)
    remember_cut(clamped, text)
    return clamped


def _clamped(
    lines: list[str], max_lines: int, max_bytes: int, head_lines: int, tail_lines: int, hint: str
) -> str:
    lines = trim_long_lines(lines)
    if len(lines) > max_lines and len(lines) > head_lines + tail_lines:
        first_hidden, last_hidden = head_lines + 1, len(lines) - tail_lines
        marker = f"\n... [lines {first_hidden:,}-{last_hidden:,} of {len(lines):,} hidden; {hint}] ...\n\n"
        clamped = "".join(lines[:head_lines]) + marker + "".join(lines[-tail_lines:])
    else:
        clamped = "".join(lines)
    return _byte_cap(clamped, max_bytes)


def clamp_tool_result(tool_name: str, output: str) -> str:
    """What a model reads of a tool's result, unless the tool already keeps to the budget."""
    return output if tool_name in WINDOWED_TOOLS else clamp_output(output)
