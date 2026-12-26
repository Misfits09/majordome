"""Binary files reach a sandbox over plain ``exec``: what is written is byte for byte what was
given, however many chunks it takes, under a path that needs quoting."""

from __future__ import annotations

import asyncio
import os
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from sandbox_driver.blobs import WRITE_CHUNK_BYTES, BlobTooLargeError, write_bytes


class _ShellSandbox:
    """Runs each command in a real ``sh``, as a container would; records them."""

    def __init__(self) -> None:
        self.commands: list[str] = []

    async def exec_command(self, session_id: str, command: str, timeout_seconds: int) -> Any:
        self.commands.append(command)
        process = await asyncio.create_subprocess_exec(
            "sh", "-c", command, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
        )
        out, err = await process.communicate()
        return SimpleNamespace(
            exit_code=process.returncode, stdout=out.decode(), stderr=err.decode()
        )


@pytest.mark.asyncio
async def test_bytes_arrive_whole_through_several_chunks(tmp_path: Path) -> None:
    sandbox = _ShellSandbox()
    data = os.urandom(WRITE_CHUNK_BYTES * 2 + 1234) + b"'\"$(rm -rf /)`\n\x00"
    target = tmp_path / "an attachment's dir" / "report (1).pdf"

    await write_bytes(sandbox, "s1", str(target), data)  # type: ignore[arg-type]

    written = await asyncio.to_thread(target.read_bytes)
    assert written == data
    assert await asyncio.to_thread(lambda: list(target.parent.iterdir())) == [target]
    assert all(len(c.encode()) < 128 * 1024 for c in sandbox.commands), "each fits one argument"


@pytest.mark.asyncio
async def test_a_file_over_the_limit_is_refused_before_anything_is_written(tmp_path: Path) -> None:
    sandbox = _ShellSandbox()
    with pytest.raises(BlobTooLargeError):
        await write_bytes(sandbox, "s1", str(tmp_path / "big"), b"x" * 11, max_bytes=10)  # type: ignore[arg-type]
    assert sandbox.commands == []
