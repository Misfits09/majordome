"""What both drivers share to read one command's output.

The wrapper (``utils.wrap_with_deadline``) ends by printing a marker with the command's exit
status on stdout and on stderr. A process the command left in the background holds the exec
stream open, so without it the stream says "still running" until the timeout.
"""

from __future__ import annotations

import codecs
import re
import uuid
from collections.abc import Callable

from sandbox_driver.exceptions import SandboxExecutionError
from sandbox_driver.file_io import Runner
from sandbox_driver.utils import BoundedOutput

_SEPARATOR = "\x1e"
# How long to keep reading once the command has ended, for what its own children still print.
BACKGROUND_GRACE_SECONDS = 1.0
BACKGROUND_NOTE = (
    "[majordome] The command finished, but a process it started in the background is still "
    "running and holds its output. What it prints from now on is not captured, and it freezes "
    "once about 100 KB of that has piled up. If it is a server or prints often, stop it and start "
    "it again with its output in a file (> server.log 2>&1 &)."
)


_PARTIAL_CHARS = 1500
_MEMORY_EVENTS = (
    "cat /sys/fs/cgroup/memory.events /sys/fs/cgroup/memory/memory.oom_control 2>/dev/null"
)


def lost_exec(streams: ExecStreams, why: str) -> SandboxExecutionError:
    """The error of a command whose end was never seen: it has no exit status to report."""
    stdout, stderr = streams.stdout.text(), streams.stderr.text()
    printed = (stdout + stderr).strip()[-_PARTIAL_CHARS:]
    return SandboxExecutionError(
        f"{why} The command's result is unknown (it did not necessarily fail or succeed, and it "
        "may still be running): check before running it again."
        + (f" Last output before that:\n{printed}" if printed else ""),
        stdout,
        stderr,
    )


async def memory_kills(run: Runner) -> int | None:
    """How many processes the sandbox's memory limit has killed since its container started."""
    result = await run(_MEMORY_EVENTS, 15)
    found = re.search(r"^oom_kill (\d+)$", result.stdout, re.MULTILINE)
    return int(found.group(1)) if found else None


def killed_for_memory(limit: str) -> str:
    return (
        f"[majordome] A process was killed because the sandbox ran out of memory (limit {limit}). "
        "Running it again as it is will fail the same way: use less memory (fewer workers, a "
        "smaller input) or ask for a larger sandbox."
    )


def sandbox_out_of_memory(limit: str) -> str:
    return (
        f"The sandbox ran out of memory (limit {limit}) and was stopped. Background processes "
        "and the files in /tmp were lost; /workspace is kept. It starts again with the next "
        "command: use less memory (fewer workers, a smaller input) or ask for a larger sandbox."
    )


def new_marker_nonce() -> str:
    return uuid.uuid4().hex


class _Stream:
    """One output stream: decoded across pieces, with the exit marker taken out."""

    def __init__(self, nonce: str) -> None:
        self.buffer = BoundedOutput()
        self.exit_code: int | None = None
        self._decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        self._prefix = f"{_SEPARATOR}mjd:{nonce}:" if nonce else ""
        self._held = ""

    def decode(self, data: bytes, final: bool = False) -> str:
        """The text now safe to show: a character or a marker split in two waits for its end."""
        text = self._held + self._decoder.decode(data, final)
        self._held = ""
        if self._prefix and self.exit_code is None:
            text = self._take_marker(text, final)
        self.buffer.append(text)
        return text

    def _take_marker(self, text: str, final: bool) -> str:
        start = text.find(self._prefix)
        if start >= 0:
            end = text.find(_SEPARATOR, start + len(self._prefix))
            status = text[start + len(self._prefix) : end] if end >= 0 else ""
            if status.isdigit():
                self.exit_code = int(status)
                return text[:start] + text[end + 1 :]
        elif not final:
            start = text.rfind(_SEPARATOR)
            if start < 0 or not self._prefix.startswith(text[start:]):
                return text
        if final:
            return text
        self._held = text[start:]
        return text[:start]


class ExecStreams:
    """Collects one exec call's stdout, stderr and the status its wrapper reported."""

    def __init__(self, on_chunk: Callable[[str], None] | None = None, nonce: str = "") -> None:
        self._streams = {"stdout": _Stream(nonce), "stderr": _Stream(nonce)}
        self._on_chunk = on_chunk

    def feed(self, name: str, data: bytes) -> None:
        self._emit(self._streams[name].decode(data))

    def close(self) -> None:
        """Flush what was held back, once the stream has ended."""
        for stream in self._streams.values():
            self._emit(stream.decode(b"", final=True))

    def _emit(self, text: str) -> None:
        if text and self._on_chunk:
            self._on_chunk(text)

    def note(self, text: str) -> None:
        """A line of the platform's own, after what the command printed on stderr."""
        stderr = self.stderr
        stderr.append(f"{'' if stderr.text().endswith((chr(10), '')) else chr(10)}{text}\n")

    @property
    def stdout(self) -> BoundedOutput:
        return self._streams["stdout"].buffer

    @property
    def stderr(self) -> BoundedOutput:
        return self._streams["stderr"].buffer

    @property
    def reported_exit(self) -> int | None:
        codes = [s.exit_code for s in self._streams.values() if s.exit_code is not None]
        return codes[0] if codes else None

    @property
    def command_finished(self) -> bool:
        """The wrapper's marker is in on both streams: all the command printed has arrived."""
        return all(s.exit_code is not None for s in self._streams.values())
