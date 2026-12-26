"""Files in a sandbox, read and written by one implementation for both drivers.

Everything runs as a command of the sandbox's own user, so a file tool can do what a shell in
that sandbox can and no more. A write follows symbolic links to the file they name, refuses a
folder, builds the new content beside the file and renames it over: a lost connection leaves
the old content, never half of it.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import shlex
from collections.abc import Awaitable, Callable
from uuid import uuid4

from sandbox_driver.exceptions import SandboxFilesystemError
from specifications.interfaces.sandbox import ExecResult

# Runs one shell command in the sandbox, with a timeout in seconds.
Runner = Callable[[str, int], Awaitable[ExecResult]]

READ_CHUNK_BYTES = 384 * 1024  # 512K base64 characters: comfortably under the output clamp
# Linux refuses one argument longer than 128 KiB (MAX_ARG_STRLEN), and the command reaches the
# sandbox as ``sh -c <command>``: 72 KiB of bytes is 96 KiB of base64, with room to spare.
WRITE_CHUNK_BYTES = 72 * 1024
MAX_FILE_BYTES = 32 * 1024 * 1024
# Above this, a command (quoted) no longer fits one argument beside its wrapper.
MAX_INLINE_COMMAND_BYTES = 110_000
_TIMEOUT_SECONDS = 60

_EXISTS = 17
_MISSING = 2
_FOLDER = 21
_NOT_REGULAR = 22


class BlobTooLargeError(SandboxFilesystemError):
    """The file is larger than the caller allowed."""


class NotAFileError(FileNotFoundError):
    """Something is at the path, and it is not a regular file."""


def _last_line(result: ExecResult) -> str:
    lines = (result.stderr or result.stdout).strip().splitlines()
    return lines[-1] if lines else f"exit status {result.exit_code}"


def _prepare_write(path: str, overwrite: bool) -> str:
    """Shell that checks the target and makes ``$tmp`` beside it (``$t``: the file written)."""
    exclusive = "" if overwrite else f'if [ -e "$p" ] || [ -L "$p" ]; then exit {_EXISTS}; fi; '
    return (
        f"p={shlex.quote(path)}; {exclusive}"
        'if [ -L "$p" ]; then t=$(readlink -f "$p") && [ -n "$t" ] || '
        '{ echo "the symbolic link cannot be followed" >&2; exit 1; }; else t=$p; fi; '
        'if [ -d "$t" ]; then echo "it is a folder, not a file" >&2; exit 1; fi; '
        'if [ -e "$t" ] && [ ! -f "$t" ]; then echo "it is not a regular file" >&2; exit 1; fi; '
        'd=$(dirname "$t"); mkdir -p "$d" || exit 1; '
        'if [ -e "$t" ] && [ ! -w "$t" ]; then echo "Permission denied" >&2; exit 1; fi; '
        'tmp=$(mktemp "$d/.majordome-write.XXXXXX") || exit 1; '
        # An edit keeps the file's owner (when allowed to) and its mode, the +x bit included.
        'if [ -e "$t" ]; then chown "$(stat -c %u:%g "$t")" "$tmp" 2>/dev/null; '
        'chmod "$(stat -c %a "$t")" "$tmp"; else chmod 644 "$tmp"; fi'
    )


async def _checked(run: Runner, command: str, path: str) -> ExecResult:
    result = await run(command, _TIMEOUT_SECONDS)
    if result.exit_code == _EXISTS:
        raise FileExistsError(f"Path already exists and overwrite=False: {path}")
    if result.exit_code != 0:
        raise SandboxFilesystemError(f"Cannot write {path}: {_last_line(result)}")
    return result


async def write_bytes(
    run: Runner,
    path: str,
    data: bytes,
    *,
    overwrite: bool = True,
    max_bytes: int = MAX_FILE_BYTES,
) -> None:
    """Replace the content of ``path`` with ``data``, all of it or nothing."""
    if len(data) > max_bytes:
        raise BlobTooLargeError(f"{path} would be {len(data)} bytes; the limit is {max_bytes}")
    # Base64 has no quote or shell character, so single quotes carry it as is.
    pieces = [
        base64.b64encode(data[start : start + WRITE_CHUNK_BYTES]).decode("ascii")
        for start in range(0, len(data), WRITE_CHUNK_BYTES)
    ] or [""]
    prepare = _prepare_write(path, overwrite)
    if len(pieces) == 1:
        store = (
            f'printf %s \'{pieces[0]}\' | base64 -d > "$tmp" && mv -f "$tmp" "$t" || '
            '{ rm -f "$tmp"; exit 1; }'
        )
        await _checked(run, f"{prepare}; {store}", path)
        return
    announce = (
        'printf %s "$t" | base64 | tr -d "\\n"; echo; printf %s "$tmp" | base64 | tr -d "\\n"'
    )
    prepared = await _checked(run, f"{prepare}; {announce}", path)
    target, partial = (
        shlex.quote(base64.b64decode(line).decode("utf-8", errors="surrogateescape"))
        for line in prepared.stdout.split()
    )
    try:
        for piece in pieces:
            await _checked(run, f"printf %s '{piece}' | base64 -d >> {partial}", path)
        # Another write of the same path may have finished since the first look.
        taken = f"if [ -e {target} ] || [ -L {target} ]; then exit {_EXISTS}; fi; "
        await _checked(run, f"{'' if overwrite else taken}mv -f {partial} {target}", path)
    except BaseException:
        # A stopped turn too: the half-built file must not stay in the workspace.
        with contextlib.suppress(Exception):
            await asyncio.shield(run(f"rm -f {partial}", _TIMEOUT_SECONDS))
        raise


async def read_bytes(run: Runner, path: str, *, max_bytes: int = MAX_FILE_BYTES) -> bytes:
    """The bytes of ``path`` (a symbolic link is followed), in pieces the output clamp keeps."""
    quoted = shlex.quote(path)
    first = await run(
        f'p={quoted}; [ -d "$p" ] && exit {_FOLDER}; [ -e "$p" ] || exit {_MISSING}; '
        f'[ -f "$p" ] || exit {_NOT_REGULAR}; s=$(stat -L -c %s "$p") || exit 1; echo "$s"; '
        # Every piece stops at the size just read: a log still being written grows meanwhile.
        # A size of 0 may be a generated file (/proc), which only reading tells.
        f'if [ "$s" -le {READ_CHUNK_BYTES} ]; then n=$s; [ "$n" -gt 0 ] || n={READ_CHUNK_BYTES}; '
        'content=$({ head -c "$n" | base64; } < "$p") || exit 1; '
        'printf %s "$content" | tr -d "\\n"; fi',
        _TIMEOUT_SECONDS,
    )
    if first.exit_code == _MISSING:
        raise FileNotFoundError(f"File not found in sandbox: {path}")
    if first.exit_code == _FOLDER:
        raise NotAFileError(f"{path} is a folder, not a file.")
    if first.exit_code == _NOT_REGULAR:
        raise NotAFileError(f"{path} is not a regular file.")
    lines = first.stdout.split()
    if first.exit_code != 0 or not lines or not lines[0].isdigit():
        raise SandboxFilesystemError(f"Failed reading {path}: {_last_line(first)}")
    size = int(lines[0])
    if size > max_bytes:
        raise BlobTooLargeError(f"{path} is {size} bytes; the limit is {max_bytes}")
    if size <= READ_CHUNK_BYTES:
        return base64.b64decode("".join(lines[1:]))
    return await _read_pieces(run, path, 0, size)


async def _read_pieces(run: Runner, path: str, offset: int, size: int) -> bytes:
    """``size`` bytes of ``path`` from ``offset``, read in whole blocks (``dd`` skips blocks)."""
    if size <= 0:
        return b""
    end, first = offset + size, offset - offset % READ_CHUNK_BYTES
    parts: list[bytes] = []
    for start in range(first, end, READ_CHUNK_BYTES):
        chunk = await run(
            f"dd if={shlex.quote(path)} bs={READ_CHUNK_BYTES} skip={start // READ_CHUNK_BYTES} "
            f"count=1 2>/dev/null | head -c {min(READ_CHUNK_BYTES, end - start)} | base64 -w0",
            _TIMEOUT_SECONDS,
        )
        if chunk.exit_code != 0:
            raise SandboxFilesystemError(f"Failed reading {path}: {_last_line(chunk)}")
        parts.append(base64.b64decode(chunk.stdout.strip()))
    data = b"".join(parts)
    if len(data) != end - first:
        raise SandboxFilesystemError(f"Short read of {path}: {len(data)} of {end - first} bytes")
    return data[offset - first :]


async def read_lines(
    run: Runner,
    path: str,
    start_line: int | None,
    end_line: int | None,
    *,
    max_bytes: int = MAX_FILE_BYTES,
) -> bytes:
    """Lines ``start_line``..``end_line`` of a file too large to be read whole. A line ends at a
    newline, as for ``grep -n``."""
    before = max(0, (start_line or 1) - 1)
    quoted = shlex.quote(path)
    end = f"stat -L -c %s {quoted}"
    if end_line is not None:
        end = f"head -n {max(0, end_line)} {quoted} | wc -c"
    found = await run(
        f": < {quoted} || exit 1; head -n {before} {quoted} | wc -c && {end}", _TIMEOUT_SECONDS
    )
    bounds = found.stdout.split()
    if found.exit_code != 0 or len(bounds) != 2 or not all(bound.isdigit() for bound in bounds):
        raise SandboxFilesystemError(f"Failed reading {path}: {_last_line(found)}")
    first, last = int(bounds[0]), int(bounds[1])
    if last - first > max_bytes:
        raise BlobTooLargeError(
            f"these lines of {path} are {last - first} bytes; the limit is {max_bytes}"
        )
    return await _read_pieces(run, path, first, last - first)


def is_too_long(command: str) -> bool:
    return len(shlex.quote(command).encode()) > MAX_INLINE_COMMAND_BYTES


async def stage_command(run: Runner, command: str) -> str:
    """Put a command too long for one argument in a file, and return the command that runs it."""
    script = f"/tmp/majordome-command-{uuid4().hex}.sh"
    await write_bytes(run, script, f'rm -f -- "$0"\n{command}'.encode())
    return f'exec "$0" {script}'
