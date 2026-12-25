"""Where a job runs on the runner: a local container (default) or the machine itself.

The platform speaks in sandbox paths (``/workspace/...``, ``/opt/majordome-harness/...``). In a
container they are real: the session's folder is mounted at ``/workspace`` and the tools image at
``/opt/majordome-harness``. Natively they are mapped onto this machine's folders.
"""

from __future__ import annotations

import asyncio
import os
import secrets
import shlex
import shutil
import sys
from pathlib import Path, PurePosixPath
from typing import Any

from majordome_runner.credentials import HOME

SANDBOX_WORKSPACE = "/workspace"
SANDBOX_TOOLS = "/opt/majordome-harness"
DEFAULT_IMAGE = "ghcr.io/misfits09/majordome-sandbox:latest"
DEFAULT_TOOLS_IMAGE = "ghcr.io/misfits09/majordome-harness-tools:latest"


def session_dir(session_id: str) -> Path:
    safe = "".join(c if c.isalnum() or c in "-_" else "-" for c in session_id)[:80]
    return HOME / "sessions" / safe


class NativeHost:
    """Jobs run directly on this machine, as the member (opt-in, where the organization allows)."""

    isolation = "native"

    def __init__(self, tools_dir: Path) -> None:
        self.tools_dir = tools_dir

    def local(self, session_id: str, text: str) -> str:
        """``text`` with sandbox paths replaced by this machine's."""
        workspace = str(session_dir(session_id) / "workspace")
        return text.replace(SANDBOX_TOOLS, str(self.tools_dir)).replace(
            SANDBOX_WORKSPACE, workspace
        )

    async def prepare(self, session_id: str) -> None:
        await asyncio.to_thread(_make_dir, session_dir(session_id) / "workspace")

    async def write_file(self, session_id: str, path: str, content: str, executable: bool) -> None:
        # Files name sandbox paths too (the MCP command in mcp.json): map them as well.
        local = self.local(session_id, content)
        await asyncio.to_thread(_write_in_workspace, session_id, path, local, executable)

    async def exec(
        self, session_id: str, command: str, workdir: str, limit_seconds: int
    ) -> dict[str, Any]:
        process = await asyncio.create_subprocess_shell(
            self.local(session_id, command),
            cwd=self.local(session_id, workdir),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        return await _collect(process, limit_seconds)

    async def spawn(
        self, session_id: str, argv: list[str], env: dict[str, str], workdir: str
    ) -> asyncio.subprocess.Process:
        local_argv = [self.local(session_id, part) for part in argv]
        merged = {**os.environ, **{k: self.local(session_id, v) for k, v in env.items()}}
        return await asyncio.create_subprocess_exec(
            *local_argv,
            cwd=self.local(session_id, workdir),
            env=merged,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )


class ContainerHost:
    """Jobs run in a local container per session, from the sandbox image, like a cloud sandbox."""

    isolation = "container"

    def __init__(self, engine: str, image: str, tools_image: str) -> None:
        self.engine = engine
        self.image = image
        self.tools_image = tools_image

    def local(self, session_id: str, text: str) -> str:
        return text

    @staticmethod
    def name(session_id: str) -> str:
        return "majordome-runner-" + session_dir(session_id).name

    async def _run(self, *args: str, limit_seconds: int = 600) -> dict[str, Any]:
        process = await asyncio.create_subprocess_exec(
            self.engine, *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
        )
        return await _collect(process, limit_seconds)

    async def prepare(self, session_id: str) -> None:
        name = self.name(session_id)
        state = await self._run("inspect", "-f", "{{.State.Running}}", name)
        if state["exit_code"] == 0 and state["stdout"].strip() == "true":
            return
        if state["exit_code"] == 0:
            await self._run("start", name)
            return
        workspace = session_dir(session_id) / "workspace"
        await asyncio.to_thread(_make_dir, workspace)
        volume = "majordome-harness-tools-" + self.tools_image.rsplit(":", 1)[-1].replace("/", "-")
        await self._ensure_tools(volume)
        created = await self._run(
            "run", "-d", "--name", name,
            "-v", f"{workspace}:{SANDBOX_WORKSPACE}",
            "-v", f"{volume}:{SANDBOX_TOOLS}:ro",
            "-w", SANDBOX_WORKSPACE,
            self.image, "sleep", "infinity",
        )  # fmt: skip
        if created["exit_code"] != 0:
            raise RuntimeError(
                f"Could not start the session's container: {created['stderr'][-500:]}"
            )

    async def _ensure_tools(self, volume: str) -> None:
        if (await self._run("volume", "inspect", volume))["exit_code"] == 0:
            return
        await self._run("volume", "create", volume)
        filled = await self._run(
            "run", "--rm", "-v", f"{volume}:/target", self.tools_image,
            "sh", "-c", f"cp -a {SANDBOX_TOOLS}/. /target/",
        )  # fmt: skip
        if filled["exit_code"] != 0:
            await self._run("volume", "rm", volume)
            raise RuntimeError(f"Could not fetch the harness tools: {filled['stderr'][-500:]}")

    async def write_file(self, session_id: str, path: str, content: str, executable: bool) -> None:
        # The workspace is this machine's folder: write it directly.
        await asyncio.to_thread(_write_in_workspace, session_id, path, content, executable)

    async def exec(
        self, session_id: str, command: str, workdir: str, limit_seconds: int
    ) -> dict[str, Any]:
        return await self._run(
            "exec", "-w", workdir, self.name(session_id), "/bin/sh", "-c", command,
            limit_seconds=limit_seconds,
        )  # fmt: skip

    async def spawn(
        self, session_id: str, argv: list[str], env: dict[str, str], workdir: str
    ) -> asyncio.subprocess.Process:
        flags = [item for name, value in env.items() for item in ("-e", f"{name}={value}")]
        return await asyncio.create_subprocess_exec(
            self.engine, "exec", "-i", "-w", workdir, *flags, self.name(session_id), *argv,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )  # fmt: skip


async def _collect(process: asyncio.subprocess.Process, limit_seconds: int) -> dict[str, Any]:
    try:
        stdout, stderr = await asyncio.wait_for(process.communicate(), limit_seconds)
    except TimeoutError:
        process.kill()
        return {"exit_code": 124, "stdout": "", "stderr": f"timed out after {limit_seconds}s"}
    return {
        "exit_code": process.returncode or 0,
        "stdout": stdout.decode(errors="replace")[-200_000:],
        "stderr": stderr.decode(errors="replace")[-50_000:],
    }


def _make_dir(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)


def _write_in_workspace(session_id: str, path: str, content: str, executable: bool) -> None:
    """Write the sandbox path ``path`` into the session's folder, never outside it.

    What runs in the session can write that folder, so a link or a ``..`` there must not make
    this process, which runs as the member, write elsewhere. Each folder is opened from the one
    above it without following links, and the file is a new one renamed over the name: what
    stood there (a link, a pipe, a hard link) is replaced, never written through.
    """
    relative = PurePosixPath(path)
    if not relative.is_relative_to(SANDBOX_WORKSPACE) or ".." in relative.parts:
        raise RuntimeError(f"The runner writes only under {SANDBOX_WORKSPACE}: {path}")
    *folders, name = relative.relative_to(SANDBOX_WORKSPACE).parts
    root = session_dir(session_id) / "workspace"
    _make_dir(root)
    directory = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        for folder in folders:
            directory = _enter(directory, folder, path)
        _replace(directory, name, content.encode(), 0o755 if executable else 0o644)
    finally:
        os.close(directory)


def _enter(directory: int, folder: str, path: str) -> int:
    """The folder's descriptor, created when missing; ``directory`` is closed."""
    try:
        os.mkdir(folder, dir_fd=directory)
    except FileExistsError:
        pass
    try:
        inner = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=directory)
    except OSError as err:
        raise RuntimeError(f"Refused to write {path}: '{folder}' is not a plain folder.") from err
    os.close(directory)
    return inner


def _replace(directory: int, name: str, data: bytes, mode: int) -> None:
    temporary = f".{secrets.token_hex(8)}.tmp"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
    descriptor = os.open(temporary, flags, mode, dir_fd=directory)
    try:
        with open(descriptor, "wb") as handle:
            handle.write(data)
            os.fchmod(handle.fileno(), mode)
        os.rename(temporary, name, src_dir_fd=directory, dst_dir_fd=directory)
    except BaseException:
        os.unlink(temporary, dir_fd=directory)
        raise


def native_tools_dir() -> Path:
    """This machine's tools folder: the supervisor from this package and the CLIs on the PATH."""
    folder = HOME / "tools"
    bin_dir = folder / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    supervisor = bin_dir / "majordome-harness"
    supervisor.write_text(
        f'#!/bin/sh\nexec {shlex.quote(sys.executable)} -m majordome_runner.supervisor "$@"\n'
    )
    supervisor.chmod(0o755)
    for cli in ("claude", "codex"):
        found = shutil.which(cli)
        link = bin_dir / cli
        if found and not link.exists():
            link.symlink_to(found)
    return folder


def container_engine() -> str | None:
    return next((engine for engine in ("docker", "podman") if shutil.which(engine)), None)
