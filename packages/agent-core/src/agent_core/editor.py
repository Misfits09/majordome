"""Resilient AST and block-replacement code editor producing unified FileDiffs."""

import difflib
import re

from specifications.interfaces.agent import FileDiff

_LINE = re.compile(r"[^\n]*\n|[^\n]+\Z")
_BOM = "\ufeff"


def split_lines(text: str) -> list[str]:
    """The lines of ``text`` with their endings, split on ``\n`` only: ``str.splitlines`` also
    breaks on form feeds and U+0085, which would then be written back as newlines."""
    return _LINE.findall(text)


def create_file_diff(
    path: str,
    original_content: str,
    modified_content: str,
    is_new_file: bool = False,
) -> FileDiff:
    """Generate a unified diff between original and modified file contents."""
    orig_lines = split_lines(original_content)
    mod_lines = split_lines(modified_content)

    diff_lines = list(
        difflib.unified_diff(
            orig_lines,
            mod_lines,
            fromfile=f"a/{path}",
            tofile=f"b/{path}",
        )
    )

    diff_text = "".join(diff_lines)
    # Past the two header lines: a removed ``-- comment`` reads as ``--- comment`` in the diff.
    additions = sum(1 for line in diff_lines[2:] if line.startswith("+"))
    deletions = sum(1 for line in diff_lines[2:] if line.startswith("-"))

    return FileDiff(
        path=path,
        diff_content=diff_text,
        additions=additions,
        deletions=deletions,
        is_new_file=is_new_file,
    )


def _find_single_match_index(source_lines: list[str], target_lines: list[str]) -> int:
    """Find the single matching slice of target_lines inside source_lines or raise ValueError."""
    target_len = len(target_lines)
    if target_len == 0:
        raise ValueError("Target block cannot be empty.")

    stripped_targets = [line.rstrip() for line in target_lines]
    match_indices: list[int] = []

    for i in range(len(source_lines) - target_len + 1):
        window = [line.rstrip() for line in source_lines[i : i + target_len]]
        if window == stripped_targets:
            match_indices.append(i)

    if not match_indices:
        raise ValueError("Target block not found in source text. Ensure context matches.")

    if len(match_indices) > 1:
        raise ValueError(
            f"Target block matches {len(match_indices)} locations in source text. "
            "Provide more surrounding context to disambiguate."
        )

    return match_indices[0]


# ``file_read`` prints each line as "<number>\t<text>" (right-aligned number).
_NUMBERED = re.compile(r"^ *\d+\t", re.MULTILINE)


def _strip_line_numbers(block: str) -> str:
    lines = split_lines(block)
    if not all(_NUMBERED.match(line) for line in lines if line.strip()):
        return block
    return "".join(_NUMBERED.sub("", line, count=1) for line in lines)


def _ending(line: str) -> str:
    return "\r\n" if line.endswith("\r\n") else "\n" if line.endswith("\n") else ""


def _ending_at(text: str, position: int) -> str:
    """The line ending in use at ``position``: the next one, else the last one before it."""
    newline = text.find("\n", position)
    if newline < 0:
        newline = text.rfind("\n", 0, position)
    return "\r\n" if newline > 0 and text[newline - 1] == "\r" else "\n"


def _block_lines(block: str) -> list[str]:
    lines = [line.removesuffix("\r") for line in block.split("\n")]
    return lines[:-1] if lines and not lines[-1] else lines


def _replace_exact(source_text: str, target_block: str, replacement_block: str) -> str:
    """Every exact occurrence replaced, each with the line ending in use where it stood."""
    first, *rest = source_text.split(target_block)
    pieces, position = [first], len(first)
    for part in rest:
        ending = _ending_at(source_text, position)
        pieces.append(re.sub(r"\r?\n", ending, replacement_block) + part)
        position += len(target_block) + len(part)
    return "".join(pieces)


def _replace_lines(
    source_text: str, source_lines: list[str], start: int, size: int, replacement_block: str
) -> list[str]:
    ending = _ending(source_lines[start]) or _ending_at(source_text, 0)
    replacement_lines = _block_lines(replacement_block)
    body = ending.join(replacement_lines)
    if replacement_lines:
        body += _ending(source_lines[start + size - 1])
    return [*source_lines[:start], body, *source_lines[start + size :]]


def _matches(source_lines: list[str], target_lines: list[str]) -> list[int]:
    """Where ``target_lines`` are, ignoring trailing spaces, without overlaps."""
    size, wanted = len(target_lines), [line.rstrip() for line in target_lines]
    found: list[int] = []
    for i in range(len(source_lines) - size + 1):
        if found and i < found[-1] + size:
            continue
        if [line.rstrip() for line in source_lines[i : i + size]] == wanted:
            found.append(i)
    return found


def count_matches(source_text: str, target_block: str) -> int:
    """How many places ``replace_block`` with ``replace_all`` changes."""
    target = target_block
    if _NUMBERED.match(target) and not _NUMBERED.search(source_text):
        target = _strip_line_numbers(target)
    exact = source_text.count(target)
    return exact or len(_matches(split_lines(source_text), _block_lines(target)))


def replace_block(
    source_text: str, target_block: str, replacement_block: str, replace_all: bool = False
) -> str:
    """
    Replace target_block with replacement_block inside source_text.

    Supports exact matching and whitespace-trimmed line matching.
    Errors if 0 matches are detected, or more than 1 without ``replace_all``. The replacement
    takes the line endings of what it replaces, and nothing outside it changes.
    """
    if source_text.startswith(_BOM):
        # The mark belongs to the file, not to its first line: set aside, then put back.
        return _BOM + replace_block(
            source_text.removeprefix(_BOM),
            target_block.removeprefix(_BOM),
            replacement_block.removeprefix(_BOM),
            replace_all,
        )
    if replace_all and not target_block.strip():
        raise ValueError("Target block cannot be empty.")
    # A block copied from ``file_read`` keeps its line-number gutter; it is not file content.
    if _NUMBERED.match(target_block) and not _NUMBERED.search(source_text):
        target_block = _strip_line_numbers(target_block)
        replacement_block = _strip_line_numbers(replacement_block)

    # 1. Exact string substitution if unambiguous
    occurrences = source_text.count(target_block)
    if occurrences == 1 or (occurrences and replace_all):
        return _replace_exact(source_text, target_block, replacement_block)

    if occurrences > 1:
        raise ValueError(
            f"Target block matches {occurrences} exact locations in source text. "
            "Provide more surrounding context to disambiguate, or set replace_all."
        )

    # 2. Resilient line-by-line whitespace-trimmed matching
    source_lines = split_lines(source_text)
    target_lines = _block_lines(target_block)
    size = len(target_lines)
    if replace_all and (found := _matches(source_lines, target_lines)):
        starts = found
    else:
        starts = [_find_single_match_index(source_lines, target_lines)]
    # Last first, so the earlier places keep their line numbers.
    for start in reversed(starts):
        source_lines = _replace_lines(source_text, source_lines, start, size, replacement_block)
    return "".join(source_lines)
