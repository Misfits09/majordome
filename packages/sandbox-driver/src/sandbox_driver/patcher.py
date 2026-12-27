"""Unified diff parsing and application engine."""

import re
from dataclasses import dataclass, field

# How far from the line its header names a hunk that matches several places is looked for.
NEAR_LINES = 10
# What a failure shows of the file, so a corrected patch needs no second read.
_SHOWN_LINES = 8
_SHOWN_LINE_CHARS = 200
_GIT_NAME = re.compile(r'--- ("?a/|/dev/null)|\+\+\+ ("?b/|/dev/null)')
# ``src/a.py`` or ``Makefile``, a date behind a tab, but not the ``i;`` of ``-- i;``.
_PLAIN_NAME = re.compile(r"(?:---|\+\+\+) [^\t;]+(?:\t.*)?$")
_HEADER = re.compile(r"^@@+\s+-(\d+)(?:,(\d+))?\s+\+(\d+)(?:,(\d+))?\s+@@")
# What may follow a patch without being part of it: a code fence, an envelope marker.
_TRAILERS = ("```", "*** ")
# What starts with a dash in a message above the diff: a list, and the rule under a mailed commit.
_MESSAGE_LINE = re.compile(r"[-+] \S|---$")
# How a line of a hunk starts: what tells a removed ``- `` line from a mail signature's ``-- ``.
_HUNK_LINE_STARTS = ("+", "-", " ", "\\", "@@")
_BOM = "\ufeff"


class PatchError(ValueError):
    """The patch cannot be applied; the message says which hunk and why."""


@dataclass
class _DiffHunk:
    header: str
    # ``None`` for a header without line numbers: the hunk is placed by its content alone.
    old_start: int | None = None
    old_count: int = 0
    new_count: int = 0
    lines: list[str] = field(default_factory=list)
    # The side(s) the diff marks as having no newline at the end of the file.
    unterminated: set[str] = field(default_factory=set)

    def side(self, tags: str) -> list[str]:
        """The hunk's lines of these kinds; an empty line is a context line."""
        return [line[1:] for line in self.lines if line[:1] in tags]

    def missing(self) -> tuple[int, int]:
        """How many more old and new lines its header announces than were read so far."""
        return self.old_count - len(self.side(" -")), self.new_count - len(self.side(" +"))

    def lacks_lines(self) -> bool:
        return max(self.missing()) > 0


def _parse_hunk_header(header: str) -> _DiffHunk:
    match = _HEADER.match(header)
    if not match:
        return _DiffHunk(header=header)
    old_start, old_count, _, new_count = match.groups()
    return _DiffHunk(
        header=header,
        old_start=int(old_start),
        old_count=int(old_count) if old_count is not None else 1,
        new_count=int(new_count) if new_count is not None else 1,
    )


def _starts_file(lines: list[str], index: int, hunk: _DiffHunk | None) -> bool:
    """Whether ``lines[index]`` and the next are a file's two names rather than changes of ``hunk``:
    ``-- i;`` replaced by ``++ i;`` reads ``--- i;`` and ``+++ i;`` too."""
    old, new, after = [*lines[index : index + 3], "", ""][:3]
    if not (old.startswith("--- ") and new.startswith("+++ ")):
        return False
    if hunk is None:
        return True
    if _GIT_NAME.match(old) and _GIT_NAME.match(new):
        return True
    if not after.startswith("@@"):
        return False
    # A header that lacks these very two lines says they are changes. Models miscount, so two
    # names of one file still start it; anything else is applied as changes, and fails when wrong.
    if hunk.old_start is not None and hunk.missing() != (1, 1):
        return True
    return names_one_file(old, new)


def names_one_file(old: str, new: str) -> bool:
    """Whether ``--- old`` and ``+++ new`` read as the two names of one file in a plain diff."""
    if not (_PLAIN_NAME.match(old) and _PLAIN_NAME.match(new)):
        return False
    names = [line[4:].split("\t")[0].strip().strip('"') for line in (old, new)]
    stripped = [name.removeprefix(prefix) for name, prefix in zip(names, ("a/", "b/"), strict=True)]
    return "/dev/null" in names or stripped[0] == stripped[1]


def _ends_section(lines: list[str], index: int, hunk: _DiffHunk) -> bool:
    """Whether the line ends the file's section rather than being part of ``hunk``."""
    line = lines[index]
    if line.startswith("diff --git ") or line.startswith(_TRAILERS):
        return True
    if line == "-- ":
        # ``git format-patch`` ends with ``-- `` and its version, after a hunk as long as its
        # header says; anywhere else the line removes ``- `` from the file.
        following = lines[index + 1 : index + 2]
        complete = hunk.old_start is not None and not hunk.lacks_lines()
        signed = bool(following and following[0])
        return complete and signed and not following[0].startswith(_HUNK_LINE_STARTS)
    return _starts_file(lines, index, hunk)


def split_marker_sections(diff: str) -> list[str]:
    """The section of each file in a diff that names its files with ``---`` and ``+++`` only."""
    raw = diff.removesuffix("\n").split("\n")
    lines = [line.removesuffix("\r") for line in raw]
    sections: list[list[str]] = []
    hunk: _DiffHunk | None = None
    for index, line in enumerate(lines):
        if _starts_file(lines, index, hunk):
            sections.append([])
            hunk = None
        elif line.startswith("@@"):
            hunk = _parse_hunk_header(line)
        elif hunk is not None:
            hunk.lines.append(line)
        if sections:
            sections[-1].append(raw[index])
    return ["\n".join(section) + "\n" for section in sections]


def _close(hunk: _DiffHunk) -> None:
    """Settle the blank lines at a hunk's end: separators, unless the header counts them in."""
    blanks = 0
    while hunk.lines and not hunk.lines[-1]:
        hunk.lines.pop()
        blanks += 1
    # An empty line inside a hunk is an empty context line written without its space.
    hunk.lines = [line or " " for line in hunk.lines]
    while (
        blanks and len(hunk.side(" -")) < hunk.old_count and len(hunk.side(" +")) < hunk.new_count
    ):
        hunk.lines.append(" ")
        blanks -= 1


def _add_line(hunk: _DiffHunk, line: str, number: int) -> None:
    if line.startswith("\\"):
        if hunk.lines:
            hunk.unterminated.add(hunk.lines[-1][:1])
    elif not line or line[0] in "+- ":
        hunk.lines.append(line)
    else:
        raise PatchError(
            f"hunk {number} ({hunk.header}) has a line that starts with neither '+', '-' nor a "
            f"space: {line[:_SHOWN_LINE_CHARS]!r}"
        )


def _refuse_change_before_hunks(lines: list[str]) -> None:
    """Refuse a change above the first ``@@``, which would be left out and reported as done."""
    hunk = next((i for i, line in enumerate(lines) if line.startswith("@@")), len(lines))
    above = lines[:hunk]
    names = next((i for i in range(hunk) if _starts_file(above, i, None)), hunk)
    starts = (i for i in range(hunk) if i == names or above[i].startswith("diff --git "))
    section = next(starts, 0)
    for index, line in enumerate(above):
        is_name = index in (names, names + 1) or _GIT_NAME.match(line)
        is_message = index < section and _MESSAGE_LINE.match(line)
        if line.startswith(("+", "-")) and not is_name and not is_message:
            raise PatchError(
                f"it changes a line ({line[:_SHOWN_LINE_CHARS]}) before its first hunk. Start "
                "every group of changes with a line '@@'."
            )


def split_into_hunks(patch_text: str) -> list[_DiffHunk]:
    """The hunks of one file's section; :class:`PatchError` when a change is in none of them."""
    lines = [line.removesuffix("\r") for line in patch_text.removesuffix("\n").split("\n")]
    _refuse_change_before_hunks(lines)
    hunks: list[_DiffHunk] = []
    current: _DiffHunk | None = None
    ended_by = ""
    for index, line in enumerate(lines):
        if hunks and current is None and line.startswith(("@@", "+", "-")):
            # Another file's hunk could land in this one, and a change left out would be reported
            # as done: what follows the end is dropped only when it changes nothing.
            raise PatchError(
                f"it goes on ({line[:_SHOWN_LINE_CHARS]}) after the line that ends this file's "
                f"section ({ended_by[:_SHOWN_LINE_CHARS]}). Send the section of one file at a "
                "time, and start each unchanged line of a hunk with a space."
            )
        if line.startswith("@@"):
            current = _parse_hunk_header(line)
            hunks.append(current)
        elif current is not None:
            if _ends_section(lines, index, current):
                current, ended_by = None, line
            else:
                _add_line(current, line, len(hunks))
    for hunk in hunks:
        _close(hunk)
    return hunks


def _numbered(lines: list[str], start: int) -> str:
    shown = lines[start : start + _SHOWN_LINES]
    return "\n".join(
        f"{number:>6}\t{line[:_SHOWN_LINE_CHARS]}"
        for number, line in enumerate(shown, start=start + 1)
    )


def _mismatch(name: str, lines: list[str], old: list[str], expected: int | None) -> PatchError:
    if expected is None:
        expected = next((i for i, line in enumerate(lines) if line == old[0]), None)
    if expected is None:
        return PatchError(f"{name} does not match the file: no line reads {old[0]!r}.")
    start = max(0, min(expected, len(lines) - 1))
    return PatchError(
        f"{name} does not match the file, which holds from line {start + 1}:\n"
        f"{_numbered(lines, start)}"
    )


def _locate(name: str, lines: list[str], old: list[str], expected: int | None) -> int:
    """Where the hunk's old lines are: at the line its header names, else the only place."""
    size = len(old)
    matches = [i for i in range(len(lines) - size + 1) if lines[i : i + size] == old]
    if expected is not None and expected in matches:
        return expected
    if expected is not None:
        near = [i for i in matches if abs(i - expected) <= NEAR_LINES]
        if len(near) == 1:
            return near[0]
    if len(matches) == 1:
        return matches[0]
    if not matches:
        raise _mismatch(name, lines, old, expected)
    places = ", ".join(str(i + 1) for i in matches[:_SHOWN_LINES])
    raise PatchError(
        f"{name} matches {len(matches)} places (lines {places}); add context lines or give the "
        "line numbers."
    )


def _position(name: str, lines: list[str], hunk: _DiffHunk, offset: int) -> int:
    old = hunk.side(" -")
    if old:
        expected = None if hunk.old_start is None else max(0, hunk.old_start - 1 + offset)
        return _locate(name, lines, old, expected)
    if hunk.old_start is None:
        raise PatchError(
            f"{name} has no line numbers and no context, so there is no place for its lines."
        )
    if not hunk.lines:
        raise PatchError(f"{name} is empty: its lines are missing.")
    # ``-10,0`` inserts after line 10.
    start = hunk.old_start - 1 if hunk.old_count else hunk.old_start
    return max(0, min(len(lines), start + offset))


def _split_endings(text: str) -> list[tuple[str, str]]:
    """``text`` as (line, its ending), splitting on ``\\n`` only."""
    pairs: list[tuple[str, str]] = []
    for line in re.findall(r"[^\n]*\n|[^\n]+\Z", text):
        body = line.removesuffix("\n").removesuffix("\r")
        pairs.append((body, line[len(body) :]))
    return pairs


def _replacement(
    hunk: _DiffHunk, source: list[tuple[str, str]], ending: str
) -> list[tuple[str, str]]:
    """The hunk's new lines: context lines as the file has them, added ones with its endings."""
    kept = iter(source)
    result: list[tuple[str, str]] = []
    for line in hunk.lines:
        if line[0] == "+":
            result.append((line[1:], ending))
        else:
            original = next(kept)
            if line[0] == " ":
                result.append(original)
    return result


def _final_ending(
    pairs: list[tuple[str, str]], hunks: list[_DiffHunk], ended: bool, ending: str
) -> str:
    """The patched text, every line ended, the last one as the file (or the diff) had it."""
    for hunk in hunks:
        if hunk.unterminated:
            ended = not hunk.unterminated & {"+", " "}
    parts = [body + (end or ending) for body, end in pairs[:-1]]
    if pairs:
        body, end = pairs[-1]
        parts.append(body + ((end or ending) if ended else ""))
    return "".join(parts)


def patch_text(original: str, patch: str) -> str:
    """``original`` with the unified diff ``patch`` applied; :class:`PatchError` when any hunk
    cannot be, so nothing is ever half applied. The file keeps its line endings."""
    hunks = split_into_hunks(patch)
    if not hunks:
        raise PatchError("the patch holds no hunk (a line starting with '@@').")
    mark = _BOM if original.startswith(_BOM) else ""
    pairs = _split_endings(original.removeprefix(_BOM))
    crlf = original.count("\r\n")
    ending = "\r\n" if crlf * 2 > original.count("\n") else "\n"
    ended = original.endswith("\n") or not original
    offset = 0
    for number, hunk in enumerate(hunks, start=1):
        if mark:
            hunk.lines = [line[0] + line[1:].removeprefix(_BOM) for line in hunk.lines]
        name = f"hunk {number} of {len(hunks)} ({hunk.header})"
        old = hunk.side(" -")
        at = _position(name, [body for body, _ in pairs], hunk, offset)
        source = pairs[at : at + len(old)]
        lines = _replacement(hunk, source, (source[0][1] if source else "") or ending)
        pairs = pairs[:at] + lines + pairs[at + len(old) :]
        if old and hunk.old_start is not None:
            offset = at - (hunk.old_start - 1)
        offset += len(lines) - len(old)
    return mark + _final_ending(pairs, hunks, ended, ending)


def apply_unified_diff(original: str, patch: str) -> tuple[bool, str]:
    """:func:`patch_text` for callers that only need to know whether it applied."""
    try:
        return True, patch_text(original, patch)
    except PatchError:
        return False, original
