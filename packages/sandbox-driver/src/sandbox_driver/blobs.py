"""Binary-safe file transfer to and from a sandbox over plain ``exec`` (see ``file_io``).

``read_file`` and ``write_file`` are text-only, so callers with bytes (attachments, previews,
git bundles) come here. It needs only POSIX tools and ``base64`` in the image, so it works the
same on the Docker and Kubernetes drivers.
"""

from __future__ import annotations

import shlex
from typing import Protocol, runtime_checkable

from sandbox_driver import file_io
from sandbox_driver.file_io import WRITE_CHUNK_BYTES, BlobTooLargeError, Runner
from specifications.interfaces.sandbox import ExecResult, SandboxDriverProtocol

DEFAULT_MAX_BYTES = 10 * 1024 * 1024

__all__ = [
    "DEFAULT_MAX_BYTES",
    "WRITE_CHUNK_BYTES",
    "BlobTooLargeError",
    "file_size",
    "read_bytes",
    "write_bytes",
]


@runtime_checkable
class ReadsFileBytes(Protocol):
    """A driver whose file tools may read more than a command of the sandbox's user can."""

    async def read_file_bytes(self, session_id: str, path: str, max_bytes: int) -> bytes: ...


def _runner(driver: SandboxDriverProtocol, session_id: str) -> Runner:
    async def run(command: str, timeout_seconds: int) -> ExecResult:
        return await driver.exec_command(session_id, command, timeout_seconds=timeout_seconds)

    return run


async def file_size(driver: SandboxDriverProtocol, session_id: str, path: str) -> int:
    result = await driver.exec_command(
        session_id, f"stat -L -c %s {shlex.quote(path)}", timeout_seconds=30
    )
    if result.exit_code != 0 or not result.stdout.strip().isdigit():
        raise FileNotFoundError(f"File not found in sandbox: {path}")
    return int(result.stdout.strip())


async def read_bytes(
    driver: SandboxDriverProtocol,
    session_id: str,
    path: str,
    *,
    max_bytes: int = DEFAULT_MAX_BYTES,
) -> bytes:
    if isinstance(driver, ReadsFileBytes):
        return await driver.read_file_bytes(session_id, path, max_bytes)
    return await file_io.read_bytes(_runner(driver, session_id), path, max_bytes=max_bytes)


async def write_bytes(
    driver: SandboxDriverProtocol,
    session_id: str,
    path: str,
    data: bytes,
    *,
    overwrite: bool = True,
    max_bytes: int = DEFAULT_MAX_BYTES,
) -> None:
    """Write ``data`` to ``path`` in the sandbox, all of it or nothing; ``FileExistsError`` when
    it is there and ``overwrite`` is False. Writes of one path at the same time leave one of
    them whole."""
    await file_io.write_bytes(
        _runner(driver, session_id), path, data, overwrite=overwrite, max_bytes=max_bytes
    )
