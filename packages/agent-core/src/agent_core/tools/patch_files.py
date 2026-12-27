"""``apply_patch`` over one or several files: which files a diff names, and all-or-nothing writes."""

from __future__ import annotations

import logging
import posixpath
import shlex
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from sandbox_driver.patcher import PatchError, names_one_file, patch_text

from agent_core.editor import create_file_diff
from agent_core.tools.text_files import read_exact, redaction_refusal
from agent_core.tools.tier2 import (
    FilePatch,
    added_file_content,
    file_not_found,
    split_file_patches,
)
from specifications.interfaces.agent import FileDiff
from specifications.interfaces.sandbox import SandboxDriverProtocol

logger = logging.getLogger(__name__)

# The files of one patch named in a result.
_NAMED_FILES = 40
_UNSUPPORTED = (
    "deleted file mode",
    "rename from ",
    "rename to ",
    "+++ /dev/null",
)


class _PartlyWritten(PatchError):
    """A write failed and some files may have kept their new content."""


@dataclass(frozen=True)
class _Change:
    """One file of a patch: where it is, its diff and whether the diff creates it."""

    name: str
    target: str
    section: str
    is_new: bool


def edited_paths(name: str, arguments: Mapping[str, Any]) -> list[str]:
    """The files an edit call names: its ``path``, else every file its patch names."""
    path = arguments.get("path") or arguments.get("file_path") or arguments.get("target_file")
    if path:
        return [str(path)]
    if name != "apply_patch":
        return []
    sections = split_file_patches(str(arguments.get("patch_content") or ""))
    return list(dict.fromkeys(section.path for section in sections))


def _refuse_unsupported(section: FilePatch) -> None:
    header = section.content.split("\n@@", 1)[0]
    if any(line.startswith(_UNSUPPORTED) for line in header.split("\n")):
        raise PatchError(
            f"'{section.path}' is deleted or renamed by the diff: do that with bash_exec "
            "(git rm, git mv) and patch only the contents."
        )


def _check_several(diff: str, sections: list[FilePatch]) -> None:
    """Refuse a diff whose file names do not say which files it changes, or that could be read
    in part."""
    lines = diff.split("\n")
    first = next((i for i, line in enumerate(lines) if line.startswith(("diff --git ", "--- "))), 0)
    if any(line.startswith("@@") for line in lines[:first]):
        raise PatchError("it holds a hunk before the first file it names.")
    for section in sections:
        names = section.content.split("\n", 2)
        if names[0].startswith("--- ") and not names_one_file(names[0], names[1]):
            raise PatchError(
                f"'{names[0]}' and '{names[1]}' name different files: for one file, give "
                "`path`; if they are lines of a hunk, give its header the right line counts."
            )


def _plan(diff: str, path: str, resolve: Callable[[str], str]) -> list[_Change]:
    """What the call changes: ``path`` (only its section of a diff of several files), or every
    file the diff names."""
    sections = split_file_patches(diff)
    # A "section" of a plain diff without a hunk is lines of the patch that read like file
    # names: the whole patch is then one file's, and refused if it is not.
    unsure = any(
        not s.content.startswith("diff --git ") and "\n@@" not in s.content for s in sections
    )
    if path.strip() and (len(sections) <= 1 or unsure):
        is_new = bool(sections) and sections[0].is_new_file
        return [_Change(path, resolve(path), diff, is_new)]
    if not sections:
        raise PatchError("the patch names no file: give `path`.")
    _check_several(diff, sections)
    if path.strip():
        wanted = resolve(path)
        mine = [s for s in sections if resolve(s.path) == wanted]
        if len(mine) != 1:
            names = ", ".join(s.path for s in sections[:_NAMED_FILES])
            raise PatchError(f"the diff has {len(mine)} sections for this file; it names: {names}.")
        sections = mine
    changes = []
    for section in sections:
        _refuse_unsupported(section)
        target = resolve(section.path)
        changes.append(_Change(section.path, target, section.content, section.is_new_file))
    if len({change.target for change in changes}) != len(changes):
        raise PatchError("the diff holds two sections for one file; send all its hunks in one.")
    return changes


async def _new_contents(
    driver: SandboxDriverProtocol, session_id: str, change: _Change
) -> tuple[str, str]:
    """``(before, after)`` for one file, writing nothing."""
    if change.is_new:
        try:
            await read_exact(driver, session_id, change.target)
        except FileNotFoundError:
            before, after = "", added_file_content(change.section)
        else:
            raise PatchError("the diff creates it, but it already exists.")
    else:
        before = await read_exact(driver, session_id, change.target)
        after = patch_text(before, change.section)
    if refusal := redaction_refusal(before, after):
        raise PatchError(refusal.removeprefix("Error: "))
    return before, after


async def _put_back(
    driver: SandboxDriverProtocol, session_id: str, change: _Change, before: str, after: str
) -> None:
    """Give a file whose write was started its old content back.

    A write that raised may have applied all the same (a timeout, a Stop) or not at all (a
    refusal): only the file says which. A new file holding something else is not ours to remove.
    """
    try:
        now: str | None = await read_exact(driver, session_id, change.target)
    except FileNotFoundError:
        now = None
    if not change.is_new:
        if now != before:
            await driver.write_file(session_id=session_id, path=change.target, content=before)
        return
    if now != after:
        return
    removed = await driver.exec_command(session_id, f"rm -f -- {shlex.quote(change.target)}")
    if removed.exit_code != 0:
        raise PatchError("it could not be removed")


async def _write_all(
    driver: SandboxDriverProtocol, session_id: str, planned: list[tuple[_Change, str, str]]
) -> None:
    """Write every file, or put back what was written: also when the turn is stopped."""
    started: list[tuple[_Change, str, str]] = []
    try:
        for change, before, after in planned:
            # Recorded before the write: one that raises may have applied.
            started.append((change, before, after))
            if change.is_new:
                await driver.write_file(session_id, change.target, after, overwrite=False)
            else:
                await driver.write_file(session_id=session_id, path=change.target, content=after)
    except BaseException as err:
        kept: list[str] = []
        for change, before, after in started:
            try:
                await _put_back(driver, session_id, change, before, after)
            except Exception:
                kept.append(change.name)
        if not kept:
            raise
        notice = f"May still hold the change, check: {', '.join(kept[:_NAMED_FILES])}."
        if not isinstance(err, Exception):
            # A cancellation stays one: answering instead would swallow the Stop.
            logger.warning("Stopped patch in session %s. %s", session_id, notice)
            raise
        raise _PartlyWritten(f"{err}. {notice}") from err


def _listed(changes: list[_Change]) -> str:
    names = ", ".join(change.name for change in changes[:_NAMED_FILES])
    rest = len(changes) - _NAMED_FILES
    return f"{names} and {rest} more" if rest > 0 else names


async def apply_patch_files(
    driver: SandboxDriverProtocol,
    session_id: str,
    diff: str,
    path: str,
    resolve: Callable[[str], str],
) -> tuple[str, list[tuple[str, FileDiff]]]:
    """Apply a unified diff; the message and ``(absolute path, change)`` for each file written."""
    if diff.count("\r\n") == diff.count("\n"):
        diff = diff.replace("\r\n", "\n")
    failed = "Failed to apply patch"
    failed += f" to '{path}', which is unchanged" if path.strip() else "; no file was changed"
    current = ""
    try:
        changes = _plan(diff, path, resolve)
        planned = []
        for change in changes:
            current = change.name
            planned.append((change, *await _new_contents(driver, session_id, change)))
        current = ""
        await _write_all(driver, session_id, planned)
    except FileNotFoundError:
        missing = current or posixpath.basename(path)
        return f"{file_not_found(resolve(missing))} No file changed.", []
    except _PartlyWritten as err:
        return f"Failed to apply patch: {err}", []
    except Exception as err:
        where = f" In '{current}':" if current and not path.strip() else ""
        return f"{failed}:{where} {err}", []
    diffs = [
        (change.target, create_file_diff(change.target, before, after, is_new_file=change.is_new))
        for change, before, after in planned
    ]
    if len(changes) == 1:
        verb = "Created" if changes[0].is_new else "Patch successfully applied to"
        return f"{verb} '{changes[0].name}'", diffs
    return f"Patch successfully applied to {len(changes)} files: {_listed(changes)}", diffs
