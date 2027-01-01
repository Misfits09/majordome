"""A pull request's diff as a tool result, on any forge: every file of a page gets its share of
the output, and one file can be read whole."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from agent_core.tools.clamp import clamp_output, trim_long_lines

DIFF_FILES_PER_PAGE = 10
# What a page may hold in all: within what a tool result keeps, so nothing is cut afterwards.
_PAGE_LINES = 360
_PAGE_BYTES = 18_000


@dataclass(frozen=True)
class FileDiff:
    path: str
    status: str
    patch: str
    # What to say when the forge gives no patch.
    missing: str = "(no patch: binary, or too large for the forge to give)"


def diff_page(number: int, files: Sequence[FileDiff], page: int) -> str:
    start = (page - 1) * DIFF_FILES_PER_PAGE
    window = files[start : start + DIFF_FILES_PER_PAGE]
    if not window:
        return f"#{number} has {len(files)} changed files; page {page} is past the end."
    lines = max(12, _PAGE_LINES // len(window) - 4)
    parts: list[str] = []
    cut: list[str] = []
    for f in window:
        patch = f.patch or f.missing
        shown = clamp_output(
            patch,
            max_lines=lines,
            max_bytes=_PAGE_BYTES // len(window),
            head_lines=lines * 2 // 3,
            tail_lines=lines // 3,
            hint="cut here",
        )
        if shown != patch:
            cut.append(f.path)
        parts.append(f"--- {f.path} ({f.status}{', cut' if shown != patch else ''})\n{shown}")
    end = start + len(window)
    more = f"; page={page + 1} for more" if end < len(files) else ""
    pages = -(-len(files) // DIFF_FILES_PER_PAGE)
    parts.append(f"[files {start + 1}-{end} of {len(files)}; page {page} of {pages}{more}]")
    if cut:
        parts.append(
            f"Cut above: {', '.join(cut)}. Read one whole with the diff action and `file`."
        )
    return "\n".join(parts)


def file_diff(number: int, files: Sequence[FileDiff], path: str, page: int) -> str:
    """One file's diff in full, in pages of whole lines."""
    found = next((f for f in files if f.path == path), None)
    if found is None:
        return f"#{number} does not change {path[:300]}: the files action lists what it does."
    pages: list[list[str]] = [[]]
    held = 0
    for line in trim_long_lines((found.patch or found.missing).splitlines()):
        size = len(line.encode("utf-8")) + 1
        if pages[-1] and (len(pages[-1]) >= _PAGE_LINES or held + size > _PAGE_BYTES):
            pages.append([])
            held = 0
        pages[-1].append(line)
        held += size
    if page > len(pages):
        return f"The diff of {path[:300]} has {len(pages)} page(s); page {page} is past the end."
    more = f"; page={page + 1} for more" if page < len(pages) else ""
    header = f"--- {found.path} ({found.status})"
    return "\n".join([header, *pages[page - 1], f"[page {page} of {len(pages)}{more}]"])
