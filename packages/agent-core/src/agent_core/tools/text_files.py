"""Reading and rewriting a workspace file for the file tools.

A tool that writes a file back must have read it byte for byte: a command's output is cut at its
cap, and a lenient decode replaces what is not UTF-8, so either one, written back, destroys the
file. These helpers read the bytes and refuse what they cannot keep exactly.
"""

from __future__ import annotations

import re
from collections import Counter
from typing import Any

from sandbox_driver.blobs import DEFAULT_MAX_BYTES, BlobTooLargeError, read_bytes

from agent_core.editor import split_lines
from agent_core.tools.clamp import DEFAULT_MAX_BYTES as SHOWN_MAX_BYTES
from agent_core.tools.clamp import MAX_LINE_CHARS, trim_long_lines

MAX_TEXT_FILE_BYTES = DEFAULT_MAX_BYTES
FILE_WINDOW_LINES = 400
# The mark redaction puts where it removed a secret (``api.services.redaction``).
_REDACTION_MARK = re.compile(r"\[REDACTED:[a-z0-9_]+\]")


class UnreadableFileError(Exception):
    """The file cannot be taken as text exactly as it is; the message says why."""


class NotUtf8Error(UnreadableFileError):
    """The file's bytes are not UTF-8, so it can be shown but not written back."""


class TooLargeFileError(UnreadableFileError):
    """The file cannot be taken whole; ranges of its lines can still be shown."""


async def _raw_bytes(driver: Any, session_id: str, path: str) -> bytes:
    try:
        return await read_bytes(driver, session_id, path, max_bytes=MAX_TEXT_FILE_BYTES)
    except BlobTooLargeError as err:
        raise TooLargeFileError(
            f"'{path}' is larger than the {MAX_TEXT_FILE_BYTES // (1024 * 1024)} MB the file "
            "tools change; work on it with shell commands (grep, sed, head)."
        ) from err


async def read_exact(driver: Any, session_id: str, path: str) -> str:
    """The whole file as it is, so that writing it back changes nothing by itself."""
    # The session's files without a sandbox are stored as text already.
    if not hasattr(driver, "exec_command"):
        return str(await driver.read_file(session_id=session_id, path=path))
    data = await _raw_bytes(driver, session_id, path)
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError as err:
        raise NotUtf8Error(
            f"'{path}' is not UTF-8 text (byte 0x{data[err.start]:02X} at offset {err.start}), so "
            "editing it here would damage it. Change it with a command that keeps its "
            "encoding, for example a short python3 script that opens it with that encoding."
        ) from err


async def read_shown(driver: Any, session_id: str, path: str) -> tuple[str, str]:
    """The file to look at, and what to tell the agent when it cannot be edited as shown."""
    if not hasattr(driver, "exec_command"):
        return str(await driver.read_file(session_id=session_id, path=path)), ""
    data = await _raw_bytes(driver, session_id, path)
    try:
        return data.decode("utf-8"), ""
    except UnicodeDecodeError:
        return data.decode("utf-8", errors="replace"), (
            f"\n[{path} is not UTF-8: characters that cannot be shown appear as \ufffd. "
            "file_edit and apply_patch refuse the file, and file_write a text holding that character.]"
        )


def redaction_refusal(before: str, after: str) -> str | None:
    """Why a write is refused when it would put a redaction mark where the file had none."""
    added = Counter(_REDACTION_MARK.findall(after)) - Counter(_REDACTION_MARK.findall(before))
    if not added:
        return None
    mark = next(iter(added))
    return (
        f"Error: nothing was written. The new content holds `{mark}`, which is not the file's "
        "text: it is the mark that hides a secret from you, and writing it would destroy the "
        "real value. Edit only other lines with file_edit, leaving that line out of the block. "
        "If the file really must contain that text, write it with a shell command."
    )


def replacement_refusal(path: str, content: str) -> str | None:
    """Why ``content`` may not overwrite a file that is not UTF-8: it holds what ``file_read``
    shows in place of the bytes it cannot display."""
    if "\ufffd" not in content:
        return None
    return (
        f"Error: nothing was written. '{path}' is not UTF-8 text and the new content holds "
        "U+FFFD, which file_read shows where it cannot display a byte: writing it would destroy "
        "those characters. Change the file with a command that keeps its encoding."
    )


def _wrapped(line: str) -> list[str]:
    if len(line) <= MAX_LINE_CHARS:
        return [line]
    pieces = [line[i : i + MAX_LINE_CHARS] for i in range(0, len(line), MAX_LINE_CHARS)]
    return [piece if piece.endswith("\n") else piece + "\n" for piece in pieces]


def _numbered(lines: list[str], first: int, line_numbers: bool) -> list[str]:
    if not line_numbers:
        return lines
    return [f"{number:>6}\t{line}" for number, line in enumerate(lines, start=first)]


def _fitting(window: list[str]) -> list[str]:
    """The leading whole lines of ``window`` that fit the output budget."""
    if len("".join(window).encode("utf-8")) <= SHOWN_MAX_BYTES:
        return window
    kept: list[str] = []
    used = 0
    for line in trim_long_lines(window):
        used += len(line.encode("utf-8"))
        if kept and used > SHOWN_MAX_BYTES:
            break
        kept.append(line)
    return kept


def render_window(
    path: str,
    content: str,
    start_line: int | None,
    end_line: int | None,
    line_numbers: bool,
    *,
    wrap_long_lines: bool = False,
) -> str:
    """Lines of a file for the model: whole lines, never a gap, with a footer that names exactly
    what is shown and where to read on.

    ``wrap_long_lines`` splits long lines instead of cutting them, for saved tool outputs that
    nothing else can read without a sandbox.
    """
    lines = split_lines(content)
    if wrap_long_lines:
        lines = [piece for line in lines for piece in _wrapped(line)]
    total = len(lines)
    first = max(1, start_line or 1)
    if total and first > total:
        return f"[{path}: has {total} lines; start_line={first} is past the end]"
    last = end_line if end_line is not None else first + FILE_WINDOW_LINES - 1
    window = _fitting(_numbered(lines[first - 1 : max(first, last)], first, line_numbers))
    body = "".join(window)
    last = first + len(window) - 1
    if total and (first > 1 or last < total):
        more = (
            f"call file_read with start_line={last + 1} to continue"
            if last < total
            else "end of file"
        )
        body += f"\n[{path}: lines {first}-{last} of {total}; {more}]"
    return body


def render_part(path: str, content: str, first: int, last: int, line_numbers: bool) -> str:
    """Lines ``first``..``last``, asked of a file whose length is not known: ``content`` is what
    the file holds of them."""
    lines = split_lines(content)
    window = _fitting(_numbered(lines, first, line_numbers))
    reached = first + len(window) - 1
    if not lines:
        note = f"the file ends before line {first}"
    elif len(window) == len(lines) and reached < last:
        note = f"lines {first}-{reached}; end of file"
    else:
        note = (
            f"lines {first}-{reached} of a very large file; "
            f"call file_read with start_line={reached + 1} to continue"
        )
    return "".join(window) + f"\n[{path}: {note}]"
