"""Filesystem and resource conversion utilities for DockerSandboxDriver."""

import io
import os
import re
import shlex

from specifications.interfaces.sandbox import FileStat


def normalize_workspace_path(path: str, default_root: str = "/workspace") -> str:
    """Canonicalize target path within the container workspace."""
    cleaned = path.strip()
    if not cleaned.startswith("/"):
        cleaned = os.path.join(default_root, cleaned)
    return os.path.normpath(cleaned)


def parse_memory_to_bytes(mem_str: str) -> int:
    """
    Parse human-readable memory string into integer byte count.

    Docker API requires IEC/SI single-letter suffixes ('m', 'g') or raw byte counts;
    standard Kubernetes style suffixes like 'Gi' or 'Mi' cause daemon parse errors.
    """
    cleaned = mem_str.strip()
    match = re.match(r"^(\d+(?:\.\d+)?)\s*([a-zA-Z]*)$", cleaned)
    if not match:
        return 4 * 1024 * 1024 * 1024

    val_str, unit_str = match.groups()
    val = float(val_str)
    units: dict[str, int] = {
        "b": 1,
        "k": 1024,
        "kb": 1000,
        "kib": 1024,
        "m": 1024 * 1024,
        "mb": 1000 * 1000,
        "mi": 1024 * 1024,
        "mib": 1024 * 1024,
        "g": 1024 * 1024 * 1024,
        "gb": 1000 * 1000 * 1000,
        "gi": 1024 * 1024 * 1024,
        "gib": 1024 * 1024 * 1024,
    }
    multiplier = units.get(unit_str.lower(), 1024 * 1024 * 1024)
    return int(val * multiplier)


def slice_lines(content: str, start_line: int | None, end_line: int | None) -> str:
    """The lines ``start_line``..``end_line`` (1-based, inclusive) of ``content``. A line ends at
    a newline only, as for ``grep -n``."""
    if start_line is None and end_line is None:
        return content
    lines = io.StringIO(content, newline="\n").readlines()
    start = max(0, start_line - 1) if (start_line is not None and start_line > 0) else 0
    end = end_line if end_line is not None else len(lines)
    return "".join(lines[start:end])


SANDBOX_UID = 1000
SANDBOX_UID_GID = f"{SANDBOX_UID}:{SANDBOX_UID}"
_DEFAULT_DROPPED_CAPABILITIES = ["NET_RAW", "SYS_ADMIN", "SYS_PTRACE", "DAC_READ_SEARCH"]


def sandbox_dropped_capabilities(require_non_root: bool) -> list[str]:
    """Capabilities to drop: everything for unprivileged sandboxes, the risky set otherwise."""
    return ["ALL"] if require_non_root else list(_DEFAULT_DROPPED_CAPABILITIES)


# A listing stays whole under the output clamp, and no folder is worth more entries than this.
MAX_LIST_BYTES = 900_000
MAX_LIST_ENTRIES = 10_000


def build_list_files_command(target_dir: str, max_depth: int) -> str:
    """List a tree with POSIX tools, so minimal images need no interpreter: one NUL-terminated
    ``kind|size|mtime|path`` record per entry, so that no file name can break the parsing.

    A file that vanishes while being listed is left out rather than failing the whole listing.
    GNU ``find`` prints the records itself; elsewhere ``stat`` is asked about each entry.
    """
    root = shlex.quote(target_dir)
    walk = f"find {root} -mindepth 1 -maxdepth {int(max_depth)}"
    each = 'for f; do s=$(stat -c "%F|%s|%Y" "$f" 2>/dev/null) && printf "%s|%s\\0" "$s" "$f"; done'
    return (
        f"if [ -d {root} ]; then "
        f"if [ ! -r {root} ] || [ ! -x {root} ]; then echo 'Permission denied' >&2; exit 1; fi; "
        "if find / -maxdepth 0 -printf '' 2>/dev/null; then "
        f"{walk} -printf '%y|%s|%T@|%p\\0' 2>/dev/null; "
        f"else {walk} -exec sh -c '{each}' sh {{}} + 2>/dev/null; fi "
        f"| head -c {MAX_LIST_BYTES}; "
        f'elif [ -e {root} ]; then f={root}; set -- "$f"; {each}; fi'
    )


def parse_list_files_output(stdout: str) -> list[FileStat]:
    """Parse ``build_list_files_command`` output, sorted by path."""
    entries: list[FileStat] = []
    # What follows the last NUL is empty, or a record the size cap cut.
    for record in stdout.split("\0")[:-1][:MAX_LIST_ENTRIES]:
        kind, size, mtime, path = record.split("|", 3)
        entries.append(
            FileStat(
                path=path,
                is_dir=kind in ("d", "directory"),
                size_bytes=int(size),
                modified_at=int(float(mtime)),
            )
        )
    return sorted(entries, key=lambda entry: entry.path)


# Exit status of a process killed by SIGKILL (128 + 9), which is what the deadline wrapper sends.
KILLED_EXIT_CODE = 137
# timeout(1) reports the kill itself as 128 + 9 on older coreutils and as its own "timed out"
# status, 124, on newer ones; a sandbox image may ship either.
DEADLINE_EXIT_CODES = frozenset({KILLED_EXIT_CODE, 124})
# The client-side wait only backstops the in-sandbox deadline, so it must outlast it.
CLIENT_DEADLINE_MARGIN_SECONDS = 10
MAX_CAPTURED_CHARS = 1_000_000


def wrap_with_deadline(command: str, timeout_seconds: int, marker: str = "") -> str:
    """Run ``command`` (in bash when available) under ``timeout -s KILL`` so a hung process dies
    inside the sandbox.

    Cancelling only the client side would leave the process running (and holding the
    sandbox's CPU) after the caller was told it timed out. Images without ``timeout`` run
    the command unwrapped, which keeps the previous behaviour. ``marker`` asks for the exit
    status to be printed when the command ends (see ``exec_stream``). The command appears once:
    the whole script is one argument, which the kernel caps at 128 KiB.
    """
    quoted = shlex.quote(command)
    run = f'"$@" "$majordome_sh" -c {quoted}'
    if marker:
        report = f"printf '\\036mjd:{marker}:%d\\036' \"$majordome_rc\""
        run = f'{run}; majordome_rc=$?; {report}; {report} >&2; exit "$majordome_rc"'
    else:
        run = f"exec {run}"
    # bash when the image has it: models write bash (``[[ ]]``, ``${PIPESTATUS[0]}``, arrays),
    # and under ``sh`` (dash) those fail with "Bad substitution". POSIX commands run the same.
    return (
        "if command -v bash >/dev/null 2>&1; then majordome_sh=bash; else majordome_sh=sh; fi; "
        "if command -v timeout >/dev/null 2>&1; "
        f"then set -- timeout -s KILL {int(timeout_seconds)}; else set --; fi; {run}"
    )


def hit_deadline(exit_code: int, elapsed_seconds: float, timeout_seconds: int) -> bool:
    """True when a command was killed by ``wrap_with_deadline`` rather than failing itself."""
    return exit_code in DEADLINE_EXIT_CODES and elapsed_seconds >= timeout_seconds - 1


class BoundedOutput:
    """Collects process output keeping the start and the end, so memory stays bounded.

    Startup noise and the final stack trace are the diagnostic parts; the middle of a runaway
    log is what gets dropped.
    """

    def __init__(self, limit: int = MAX_CAPTURED_CHARS) -> None:
        self._half = limit // 2
        self._head = ""
        self._tail = ""
        self._dropped = 0

    def append(self, chunk: str) -> None:
        room = self._half - len(self._head)
        if room > 0:
            self._head += chunk[:room]
            chunk = chunk[room:]
        if not chunk:
            return
        self._tail += chunk
        if len(self._tail) > self._half:
            self._dropped += len(self._tail) - self._half
            self._tail = self._tail[-self._half :]

    def text(self) -> str:
        if not self._dropped:
            return self._head + self._tail
        return f"{self._head}\n[... {self._dropped} characters of output dropped ...]\n{self._tail}"


_STORAGE_UNITS = {
    "Ki": 1024,
    "Mi": 1024**2,
    "Gi": 1024**3,
    "Ti": 1024**4,
    "K": 1000,
    "M": 1000**2,
    "G": 1000**3,
}


def parse_storage_bytes(quantity: str) -> int | None:
    """``"20Gi"`` -> bytes; None for an empty or unknown quantity."""
    match = re.match(r"^(\d+)([KMGT]i?)?$", quantity.strip())
    if not match:
        return None
    return int(match.group(1)) * _STORAGE_UNITS.get(match.group(2) or "", 1)
