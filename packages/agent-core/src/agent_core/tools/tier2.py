"""Tier 2 sandbox execution tools delegating to SandboxDriverProtocol."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Protocol, TypedDict

from sandbox_driver.exceptions import SandboxTimeoutError
from sandbox_driver.file_io import NotAFileError
from sandbox_driver.patcher import (
    PatchError,
    patch_text,
    split_into_hunks,
    split_marker_sections,
)

from agent_core.editor import create_file_diff, replace_block
from agent_core.tools.clamp import clamp_output
from agent_core.tools.globbing import (
    any_depth,
    matching,
    rg_in,
    search_command,
    search_from,
    whole_path_globs,
)
from agent_core.tools.globbing import sh_quote as _sh_quote
from agent_core.tools.live_output import live_chunk
from agent_core.tools.text_files import (
    FILE_WINDOW_LINES,
    NotUtf8Error,
    TooLargeFileError,
    UnreadableFileError,
    read_exact,
    read_shown,
    redaction_refusal,
    render_part,
    render_window,
    replacement_refusal,
)
from specifications.interfaces.agent import FileDiff
from specifications.interfaces.sandbox import SandboxDriverProtocol


async def bash_exec(
    driver: SandboxDriverProtocol,
    session_id: str,
    command: str,
    timeout_seconds: int = 120,
    workdir: str = "/workspace",
) -> str:
    """Execute a shell command inside the active sandbox environment."""
    try:
        result = await driver.exec_command(
            session_id=session_id,
            command=command,
            workdir=workdir,
            timeout_seconds=timeout_seconds,
            on_stdout_chunk=live_chunk(),
        )
    except SandboxTimeoutError as err:
        sections = [
            f"Command timed out after {timeout_seconds}s and was stopped. For a server, a "
            "watcher or a long build use process_start instead (it returns at once)."
        ]
        sections += _streams(err.stdout, err.stderr, "Output before it was stopped")
        return "\n\n".join(sections)

    if result.exit_code == 0:
        stdout = result.stdout or ""
        if not stdout.strip() and not (result.stderr or "").strip():
            return "(Command completed with no output)"
        # Warnings, progress and many tools' normal output go to stderr: it is kept.
        if not (result.stderr or "").strip():
            return clamp_output(stdout)
        return "\n\n".join(_streams(stdout, result.stderr, None))

    return "\n\n".join(
        [
            f"Command failed with exit code {result.exit_code}",
            *_streams(result.stdout, result.stderr, None),
        ]
    )


def _streams(stdout: str, stderr: str, title: str | None) -> list[str]:
    sections = [title] if title else []
    if (stdout or "").strip():
        sections.append(f"STDOUT:\n{clamp_output(stdout.strip())}")
    if (stderr or "").strip():
        sections.append(f"STDERR:\n{clamp_output(stderr.strip())}")
    if title and len(sections) == 1:
        sections.append("(no output)")
    return sections


class FileAccess(Protocol):
    """What the file tools need: a sandbox driver, or the session's files without a sandbox."""

    async def read_file(
        self,
        session_id: str,
        path: str,
        start_line: int | None = None,
        end_line: int | None = None,
    ) -> str: ...

    async def write_file(
        self, session_id: str, path: str, content: str, overwrite: bool = True
    ) -> None: ...


def file_not_found(path: str) -> str:
    return f"Error: File not found at path '{path}'"


async def file_read(
    driver: FileAccess,
    session_id: str,
    path: str,
    start_line: int | None = None,
    end_line: int | None = None,
    line_numbers: bool = True,
) -> str:
    """Read a file with line numbers, a window of it at a time (``render_window``)."""
    try:
        content, note = await read_shown(driver, session_id, path)
    except NotAFileError as err:
        return f"Error: {err}"
    except FileNotFoundError:
        return file_not_found(path)
    except TooLargeFileError:
        return await _large_file(driver, session_id, path, start_line, end_line, line_numbers)
    except UnreadableFileError as err:
        return f"Error: {err}"
    except Exception as err:
        return f"Error reading file '{path}': {err}"
    return render_window(path, content, start_line, end_line, line_numbers) + note


async def _large_file(
    driver: FileAccess,
    session_id: str,
    path: str,
    start_line: int | None,
    end_line: int | None,
    line_numbers: bool,
) -> str:
    """Lines of a file too large to be read whole, so of unknown length."""
    first = max(1, start_line or 1)
    last = max(first, end_line if end_line is not None else first + FILE_WINDOW_LINES - 1)
    try:
        content = await driver.read_file(session_id, path, start_line=first, end_line=last)
    except Exception as err:
        return f"Error reading file '{path}': {err}"
    return render_part(path, content, first, last, line_numbers)


async def file_write(
    driver: FileAccess,
    session_id: str,
    path: str,
    content: str,
    overwrite: bool = True,
) -> tuple[str, FileDiff | None]:
    """Write or overwrite file contents in the sandbox workspace; the change as a diff."""
    before: str | None = None
    comparable = True
    try:
        before = await read_exact(driver, session_id, path)
    except NotUtf8Error:
        if refusal := replacement_refusal(path, content):
            return refusal, None
        comparable = False
    except FileNotFoundError:
        before = None
    except Exception:
        comparable = False  # it may be there: never said to be new
    if refusal := redaction_refusal(before or "", content):
        return refusal, None
    try:
        await driver.write_file(
            session_id=session_id, path=path, content=content, overwrite=overwrite
        )
    except FileExistsError:
        return f"Error: File already exists at path '{path}' and overwrite=False", None
    except Exception as err:
        return f"Error writing file '{path}': {err}", None
    message = f"Successfully wrote {len(content)} characters to '{path}'"
    if not comparable:
        return message, None
    return message, create_file_diff(path, before or "", content, is_new_file=before is None)


async def _patch_file(
    driver: FileAccess, session_id: str, path: str, patch_content: str
) -> tuple[str, str]:
    """Patch one file from its exact content; the content before and after.

    The patch is applied here, not by the driver, whose own read may cut or re-encode the file.
    """
    original = await read_exact(driver, session_id, path)
    modified = patch_text(original, patch_content)
    if refusal := redaction_refusal(original, modified):
        raise PatchError(refusal.removeprefix("Error: "))
    await driver.write_file(session_id=session_id, path=path, content=modified)
    return original, modified


async def apply_patch(
    driver: SandboxDriverProtocol,
    session_id: str,
    path: str,
    patch_content: str,
) -> tuple[str, FileDiff | None]:
    """Apply a unified diff patch to a file in the workspace; the change as a diff."""
    try:
        before, after = await _patch_file(driver, session_id, path, patch_content)
    except FileNotFoundError:
        return file_not_found(path), None
    except Exception as err:
        return f"Failed to apply patch to '{path}', which is unchanged: {err}", None
    return f"Patch successfully applied to '{path}'", create_file_diff(path, before, after)


@dataclass(frozen=True)
class FilePatch:
    """One file's section of a possibly multi-file unified diff."""

    path: str
    content: str
    is_new_file: bool = False


def _normalize_diff_path(value: str) -> str:
    cleaned = value.strip().strip('"')
    if cleaned == "/dev/null":
        return ""
    for prefix in ("a/", "b/"):
        if cleaned.startswith(prefix):
            cleaned = cleaned[len(prefix) :]
            break
    return cleaned[2:] if cleaned.startswith("./") else cleaned


def _diff_lines(diff_content: str) -> list[str]:
    """Split on ``\n`` only, so a CRLF file's lines keep their ``\r``."""
    return diff_content.removesuffix("\n").split("\n")


def _path_from_git_header(line: str) -> str:
    _, sep, rest = line.partition(" b/")
    if sep:
        return _normalize_diff_path("b/" + rest)
    return _normalize_diff_path(line.rsplit(" ", 1)[-1])


def _is_new_file_block(lines: list[str]) -> bool:
    return any(
        line.startswith("new file mode")
        or (line.startswith("--- ") and line[4:].strip().strip('"') == "/dev/null")
        for line in lines
    )


def _split_git_patches(diff_content: str) -> list[FilePatch]:
    blocks: list[list[str]] = []
    for line in _diff_lines(diff_content):
        if line.startswith("diff --git "):
            blocks.append([])
        if blocks:
            blocks[-1].append(line)
    patches: list[FilePatch] = []
    for block in blocks:
        path = _path_from_git_header(block[0])
        if path:
            patches.append(
                FilePatch(
                    path=path,
                    content="\n".join(block) + "\n",
                    is_new_file=_is_new_file_block(block),
                )
            )
    return patches


def _split_marker_patches(diff_content: str) -> list[FilePatch]:
    patches: list[FilePatch] = []
    for section in split_marker_sections(diff_content):
        block = _diff_lines(section)
        path = _normalize_diff_path(block[0][4:])
        if not path:
            path = _normalize_diff_path(block[1][4:])
        if path:
            patches.append(
                FilePatch(
                    path=path,
                    content=section,
                    is_new_file=_is_new_file_block(block),
                )
            )
    return patches


def split_file_patches(diff_content: str) -> list[FilePatch]:
    """Split a unified diff into per-file sections, git-style or plain markers."""
    if diff_content.count("\r\n") == diff_content.count("\n"):
        # Its headers end in CRLF too, which git never writes: the text was converted on its way,
        # and the endings say nothing of the file's.
        diff_content = diff_content.replace("\r\n", "\n")
    if re.search(r"(?m)^diff --git ", diff_content):
        return _split_git_patches(diff_content)
    return _split_marker_patches(diff_content)


def extract_file_patch(diff_content: str, path: str) -> FilePatch | None:
    """Return the single file section of ``path`` from a multi-file diff, if present."""
    target = _normalize_diff_path(path)
    if not target:
        return None
    found = [patch for patch in split_file_patches(diff_content) if patch.path == target]
    if len(found) > 1:
        raise PatchError(
            f"the diff holds {len(found)} sections for this file; send one with all its hunks."
        )
    return found[0] if found else None


def _added_lines(section: str) -> str:
    """Reconstruct new-file content from a creation diff's added lines."""
    added: list[str] = []
    in_hunk = ended = False
    for line in _diff_lines(section):
        if line.startswith("@@"):
            in_hunk = ended = True
        elif in_hunk and line.startswith("+"):
            added.append(line[1:])
        elif in_hunk and line.startswith("\\"):
            ended = False
    return "\n".join(added) + ("\n" if added and ended else "")


async def _create_from_patch(
    driver: FileAccess, session_id: str, path: str, section: str
) -> tuple[str, str]:
    split_into_hunks(section)  # refuses lines that would be left out of the new file
    content = _added_lines(section)
    if refusal := redaction_refusal("", content):
        raise PatchError(refusal.removeprefix("Error: "))
    await driver.write_file(session_id=session_id, path=path, content=content, overwrite=False)
    return "", content


async def apply_diff_file(
    driver: SandboxDriverProtocol,
    session_id: str,
    diff_content: str,
    path: str,
) -> tuple[str, FileDiff | None]:
    """Apply only one file's hunks from a multi-file diff to the workspace."""
    try:
        patch = extract_file_patch(diff_content, path)
        if patch is None:
            return f"Error: no diff section found for '{path}' in the provided patch", None
        apply = _create_from_patch if patch.is_new_file else _patch_file
        original, modified = await apply(driver, session_id, path, patch.content)
    except FileNotFoundError:
        return f"Error: cannot read '{path}' before applying the patch: not found", None
    except Exception as err:
        return f"Error applying patch for '{path}', which is unchanged: {err}", None

    diff = create_file_diff(path, original, modified, is_new_file=patch.is_new_file)
    action = "Created" if patch.is_new_file else "Applied patch to"
    return f"{action} '{path}' (+{diff.additions}/-{diff.deletions})", diff


async def file_edit(
    driver: FileAccess,
    session_id: str,
    path: str,
    target_block: str,
    replacement_block: str,
) -> tuple[str, FileDiff | None]:
    """Perform resilient block replacement on a file in the workspace."""
    try:
        original = await read_exact(driver, session_id, path)
        modified = replace_block(original, target_block, replacement_block)
        if refusal := redaction_refusal(original, modified):
            return refusal, None
        await driver.write_file(session_id=session_id, path=path, content=modified)
        diff = create_file_diff(path, original, modified)
        return f"Successfully edited '{path}' (+{diff.additions}/-{diff.deletions})", diff
    except FileNotFoundError:
        return file_not_found(path), None
    except ValueError as err:
        # A block holding a redaction mark never matches the file: say why.
        refusal = redaction_refusal("", target_block)
        return refusal or f"Error: {err}", None
    except Exception as err:
        return f"Error editing file '{path}': {err}", None


async def list_dir(
    driver: SandboxDriverProtocol,
    session_id: str,
    path: str = ".",
) -> str:
    """List directory contents with a long-format, human-readable listing."""
    result = await driver.exec_command(
        session_id=session_id,
        command=f"ls -la -- {_sh_quote(path)} 2>&1 || ls -la {_sh_quote(path)}",
        timeout_seconds=30,
    )
    output = (result.stdout or "").strip() or (result.stderr or "").strip()
    if not output:
        return f"(empty directory: {path})"
    return clamp_output(output)


MAX_GREP_CONTEXT_LINES = 10


async def grep_search(
    driver: SandboxDriverProtocol,
    session_id: str,
    pattern: str,
    path: str = ".",
    file_glob: str | None = None,
    case_sensitive: bool = True,
    max_results: int = 200,
    context_lines: int = 0,
    files_only: bool = False,
) -> str:
    """Search file contents recursively for a regex pattern (ripgrep with grep fallback).

    ``context_lines`` adds that many lines around each match, so a search rarely needs a second
    read of the file; ``files_only`` lists the files that match instead of the lines.
    """
    quoted_pattern = _sh_quote(pattern)
    limit = max(1, min(max_results, 1000))
    context = max(0, min(context_lines, MAX_GREP_CONTEXT_LINES))

    if files_only:
        rg_flags = ["--files-with-matches", "--color=never"]
        grep_flags = ["-lE", "-I"]
    else:
        rg_flags = ["--line-number", "--no-heading", "--color=never"]
        grep_flags = ["-nE", "-I"]
        if context:
            rg_flags.append(f"-C{context}")
            grep_flags.append(f"-C{context}")
    if not case_sensitive:
        rg_flags.append("--ignore-case")
        grep_flags.append("-i")

    async def search(glob: str | None) -> str:
        found = search_command(rg_flags, grep_flags, quoted_pattern, path, glob)
        command = f"{{ {found}; }} 2>&1 | head -n {limit}"
        result = await driver.exec_command(
            session_id=session_id, command=command, timeout_seconds=60
        )
        return clamp_output((result.stdout or "").strip())

    if output := await search_from(search, path, file_glob):
        return output
    if file_glob:
        file_glob = any_depth(file_glob, path) or file_glob
    return await _no_match_message(driver, session_id, pattern, path, file_glob, case_sensitive)


# Files listed when ripgrep's filters hid the only matches; more than this says "and more".
_SKIPPED_SHOWN = 5


async def _no_match_message(
    driver: SandboxDriverProtocol,
    session_id: str,
    pattern: str,
    path: str,
    file_glob: str | None,
    case_sensitive: bool,
) -> str:
    """ "No matches", unless ripgrep's own filters hid some.

    ripgrep skips hidden files and whatever a ``.gitignore``/``.ignore`` excludes, which ``grep
    -r`` does not read past. A repository that ignores the directory the agent is looking for
    (generated manifests, vendored charts) made a search look empty while ``bash grep`` found
    the text, and an agent took "No matches" for "it does not exist here".
    """
    plain = f"No matches found for pattern {pattern!r} in {path!r}."
    quoted_pattern, quoted_path = _sh_quote(pattern), _sh_quote(path)
    flags = ["--files-with-matches", "--color=never", "--no-ignore", "--hidden", "-g", "'!.git'"]
    if not case_sensitive:
        flags.append("--ignore-case")
    probe = rg_in(flags, quoted_pattern, path, file_glob)
    result = await driver.exec_command(
        session_id=session_id,
        command=f"command -v rg >/dev/null 2>&1 && {probe} 2>/dev/null | "
        f"head -n {_SKIPPED_SHOWN + 1}",
        timeout_seconds=60,
    )
    skipped = [line for line in (result.stdout or "").splitlines() if line.strip()]
    if not skipped:
        return plain
    listed = ", ".join(skipped[:_SKIPPED_SHOWN]) + (
        ", and more" if len(skipped) > _SKIPPED_SHOWN else ""
    )
    return (
        f"{plain}\nBut files that this search skips do match: {listed}. It skips hidden files and "
        "those a .gitignore or .ignore excludes. To search them, run in bash_exec: "
        f"rg --no-ignore --hidden -e {quoted_pattern} {quoted_path}"
    )


GLOB_LIMIT = 500
_GLOB_MORE = "__MAJORDOME_GLOB_TOTAL__"


# How the files are listed; ``.git``, and what the repository ignores, stay out.
_LISTING = (
    "(if command -v rg >/dev/null 2>&1; then rg --files --hidden --glob '!.git'; "
    "elif command -v fd >/dev/null 2>&1; then fd --type f --hidden --exclude .git .; "
    "else find . \\( -name .git -o -name node_modules -o -name .venv -o -name venv "
    "-o -name __pycache__ -o -name dist -o -name build \\) -prune -o -type f -print; fi) 2>/dev/null"
)


async def _matching_files(
    driver: SandboxDriverProtocol, session_id: str, path: str, globs: list[str]
) -> str:
    command = (
        f"found=$( {matching(path, _LISTING, globs)} | sort ); "
        f'[ -n "$found" ] || exit 0; printf "%s\\n" "$found" | head -n {GLOB_LIMIT}; '
        f'total=$(printf "%s\\n" "$found" | wc -l); '
        f'[ "$total" -gt {GLOB_LIMIT} ] && echo "{_GLOB_MORE} $total"; true'
    )
    result = await driver.exec_command(session_id=session_id, command=command, timeout_seconds=60)
    lines = (result.stdout or "").strip().splitlines()
    if lines and lines[-1].startswith(_GLOB_MORE):
        total = lines[-1].split()[-1]
        lines[-1] = f"[{GLOB_LIMIT} of {total} matches shown; narrow the pattern or the path]"
    return clamp_output("\n".join(lines), max_lines=GLOB_LIMIT + 1)


async def glob_files(
    driver: SandboxDriverProtocol,
    session_id: str,
    pattern: str,
    path: str = ".",
) -> str:
    """Find files matching a glob pattern (``**``, ``{a,b}`` and ``[abc]``).

    Files are listed the way a developer's tools see the repository: ``rg --files`` honours
    ``.gitignore``, then ``fd``, then ``find`` skipping ``.git`` and dependency or build folders,
    so ``**/*.py`` is not drowned in a virtual environment before the cap is reached.
    """
    globs = whole_path_globs(pattern, path)
    if found := await _matching_files(driver, session_id, path, globs):
        return found
    if deeper := any_depth(pattern, path):
        if found := await _matching_files(driver, session_id, path, [deeper]):
            return f"{found}\n[Matched at any depth: nothing matches from {path!r} itself.]"
        globs.append(deeper)
    return await _no_file_message(driver, session_id, pattern, path, globs)


async def _no_file_message(
    driver: SandboxDriverProtocol, session_id: str, pattern: str, path: str, globs: list[str]
) -> str:
    """ "No files", unless ignored files match."""
    message = f"No files matched pattern {pattern!r} under {path!r}."
    listing = "rg --files --hidden --no-ignore --glob '!.git' 2>/dev/null"
    result = await driver.exec_command(
        session_id=session_id,
        command=f"command -v rg >/dev/null 2>&1 && {matching(path, listing, globs)} | "
        f"head -n {_SKIPPED_SHOWN + 1}",
        timeout_seconds=60,
    )
    skipped = [line for line in (result.stdout or "").splitlines() if line.strip()]
    if not skipped:
        return message
    listed = ", ".join(skipped[:_SKIPPED_SHOWN]) + (
        ", and more" if len(skipped) > _SKIPPED_SHOWN else ""
    )
    return f"{message}\nIgnored files (.gitignore or .ignore) do match: {listed}."


async def git_status(
    driver: SandboxDriverProtocol,
    session_id: str,
    workdir: str = "/workspace",
) -> str:
    """Return the structured porcelain git status of the workspace."""
    result = await driver.exec_command(
        session_id=session_id,
        command="git status --porcelain=v1 --branch",
        workdir=workdir,
        timeout_seconds=30,
    )
    if result.exit_code != 0:
        # Never "clean": git may refuse a repository it cannot trust or cannot read.
        why = (result.stderr or result.stdout or "").strip()
        if "not a git repository" in why:
            return "Error: workspace is not a git repository"
        return clamp_output(f"Error: git status failed (exit {result.exit_code}): {why}")
    output = (result.stdout or "").strip()
    return clamp_output(output) if output else "(clean working tree)"


async def git_diff(
    driver: SandboxDriverProtocol,
    session_id: str,
    path: str | None = None,
    staged: bool = False,
    stat_only: bool = False,
    workdir: str = "/workspace",
) -> str:
    """Show the current unified git diff (optionally staged, scoped, or stat-only)."""
    parts = ["git diff --stat"] if stat_only else ["git diff"]
    if staged:
        parts.append("--cached")
    if path:
        parts += ["--", _sh_quote(path)]
    result = await driver.exec_command(
        session_id=session_id,
        command=" ".join(parts) + " 2>&1",
        workdir=workdir,
        timeout_seconds=30,
    )
    output = (result.stdout or "").strip()
    return clamp_output(output) if output else "(no differences)"


class GitLogEntry(TypedDict):
    """A parsed commit: identity, date, subject and the files it touched."""

    sha: str
    author: str
    date: str
    subject: str
    files: list[str]


# `%x1e`/`%x1f` are git's escapes for the ASCII record/unit separators. Using git
# escapes keeps the command line ASCII-safe while still giving an unambiguous,
# newline-tolerant envelope to parse.
_GIT_LOG_RECORD_SEP = "\x1e"
_GIT_LOG_FIELD_SEP = "\x1f"
_GIT_LOG_PRETTY_FORMAT = "%x1e%H%x1f%an%x1f%ad%x1f%s"


def parse_git_log(output: str) -> list[GitLogEntry]:
    """Parse ``git log --name-only`` output into structured entries."""
    entries: list[GitLogEntry] = []
    current: GitLogEntry | None = None
    # Split on '\n' deliberately: str.splitlines() also breaks on the ASCII record
    # separator (\x1e) that marks each commit, which would shred every record.
    for line in output.split("\n"):
        if _GIT_LOG_RECORD_SEP in line:
            _, _, payload = line.partition(_GIT_LOG_RECORD_SEP)
            fields = payload.split(_GIT_LOG_FIELD_SEP)
            sha, author, date, subject = [*fields, "", "", "", ""][:4]
            current = GitLogEntry(sha=sha, author=author, date=date, subject=subject, files=[])
            entries.append(current)
        elif current is not None and line.strip():
            current["files"].append(line.strip())
    return entries


def format_git_log(entries: list[GitLogEntry]) -> str:
    """Render parsed commits as a compact, readable block."""
    lines: list[str] = []
    for entry in entries:
        files = ", ".join(entry["files"]) if entry["files"] else "(no files changed)"
        lines.append(f"{entry['sha'][:8]} {entry['date']} {entry['author']}: {entry['subject']}")
        lines.append(f"  files: {files}")
    return "\n".join(lines)


async def git_log(
    driver: SandboxDriverProtocol,
    session_id: str,
    max_count: int = 20,
    path: str | None = None,
    author: str | None = None,
    workdir: str = "/workspace",
) -> str:
    """Return structured commit history (author, date, subject, changed files)."""
    count = max(1, min(max_count, 100))
    parts = [
        "git log",
        f"-n {count}",
        "--date=short",
        "--name-only",
        f"--pretty=format:{_sh_quote(_GIT_LOG_PRETTY_FORMAT)}",
    ]
    if author:
        parts.append(f"--author={_sh_quote(author)}")
    if path:
        parts += ["--", _sh_quote(path)]
    command = (
        "git rev-parse --is-inside-work-tree >/dev/null 2>&1 || "
        "{ echo 'Error: workspace is not a git repository'; exit 0; }; " + " ".join(parts) + " 2>&1"
    )
    result = await driver.exec_command(
        session_id=session_id, command=command, workdir=workdir, timeout_seconds=30
    )
    raw = result.stdout or ""
    # str.strip() treats \x1e as whitespace and would eat the first record separator,
    # so the emptiness/error guards run on a stripped copy while parsing sees the raw text.
    stripped = raw.strip()
    if not stripped or stripped.startswith("Error:"):
        return stripped or "(no commits)"
    entries = parse_git_log(raw)
    if not entries:
        return "(no commits)"
    return clamp_output(format_git_log(entries))


async def run_tests(
    driver: SandboxDriverProtocol,
    session_id: str,
    command: str | None = None,
    timeout_seconds: int = 600,
    workdir: str = "/workspace",
) -> str:
    """Detect and run the project test suite, returning a parsed pass/fail summary."""
    if command:
        test_cmd = command
        framework = "custom"
    else:
        test_cmd, framework = _detect_test_command()

    result = await driver.exec_command(
        session_id=session_id,
        command=test_cmd,
        workdir=workdir,
        timeout_seconds=timeout_seconds,
        on_stdout_chunk=live_chunk(),
    )
    raw = "\n".join(
        part for part in ((result.stdout or "").strip(), (result.stderr or "").strip()) if part
    )
    detected = _extract_framework(raw) or framework
    verdict = "PASSED" if result.exit_code == 0 else f"FAILED (exit {result.exit_code})"
    header = f"[{detected}] Tests {verdict}"
    summary = _summarize_test_output(raw)
    if summary:
        header += f" — {summary}"
    body = clamp_output(raw) if raw else "(no test output)"
    return f"{header}\n\n{body}"


def _detect_test_command() -> tuple[str, str]:
    """Detect the test runner for the workspace, returning (command, framework_label)."""
    return (
        "if [ -f package.json ] && command -v npm >/dev/null 2>&1; then "
        "echo '__MAJORDOME_FRAMEWORK__:npm'; npm test --silent; "
        "elif [ -f Cargo.toml ] && command -v cargo >/dev/null 2>&1; then "
        "echo '__MAJORDOME_FRAMEWORK__:cargo'; cargo test; "
        "elif [ -f go.mod ] && command -v go >/dev/null 2>&1; then "
        "echo '__MAJORDOME_FRAMEWORK__:go'; go test ./...; "
        "elif [ -f pyproject.toml ] || [ -f pytest.ini ] || [ -f tox.ini ] || [ -d tests ]; then "
        "echo '__MAJORDOME_FRAMEWORK__:pytest'; "
        "if command -v pytest >/dev/null 2>&1; then pytest -q; else python3 -m pytest -q; fi; "
        "else echo '__MAJORDOME_FRAMEWORK__:none'; "
        "echo 'No supported test framework detected (npm, cargo, go, pytest).'; exit 2; fi",
        "auto",
    )


def _extract_framework(output: str) -> str:
    """Read the framework marker emitted by the auto-detection script, if present."""
    import re

    match = re.search(r"__MAJORDOME_FRAMEWORK__:(\w+)", output)
    return match.group(1) if match else ""


def _summarize_test_output(output: str) -> str:
    """Extract a concise pass/fail summary line from common test-runner output."""
    import re

    if not output:
        return ""
    patterns = [
        r"\d+ passed[^\n]*",
        r"\d+ failed[^\n]*",
        r"test result: [^\n]*",
        r"Tests:\s+[^\n]*",
        r"\d+ passing[^\n]*",
        r"\bok\s+\S+",
        r"FAILED[^\n]*",
    ]
    for pattern in patterns:
        found = re.search(pattern, output)
        if found:
            return found.group(0).strip()
    return ""
