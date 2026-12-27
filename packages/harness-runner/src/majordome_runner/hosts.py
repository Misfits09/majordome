"""Where a job runs on the runner: a local container (default) or the machine itself.

The platform speaks in sandbox paths (``/workspace/...``, ``/opt/majordome-harness/...``). In a
container they are real: the session's folder is mounted at ``/workspace`` and the tools image at
``/opt/majordome-harness``. Natively they are mapped onto this machine's folders.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import secrets
import shlex
import shutil
import sys
import time
from pathlib import Path, PurePosixPath
from typing import Any

from majordome_runner.credentials import HOME, codex_login

SANDBOX_WORKSPACE = "/workspace"
SANDBOX_TOOLS = "/opt/majordome-harness"
DEFAULT_IMAGE = "ghcr.io/misfits09/majordome-sandbox:latest"
DEFAULT_TOOLS_IMAGE = "ghcr.io/misfits09/majordome-harness-tools:latest"
# Fills the tools volume once, whoever asks first: the lock serialises those asking at once, and
# the marker is written last, so a copy that was cut short is made again. The platform's Docker
# driver fills its volume with the same script.
HARNESS_TOOLS_FILL = (
    "flock /target/.lock sh -c '[ -f /target/.complete ] || "
    "{ find /target -mindepth 1 -maxdepth 1 ! -name .lock -exec rm -rf {} + && "
    f"cp -a {SANDBOX_TOOLS}/. /target/ && sync && touch /target/.complete; }}'"
)


# Where a container finds the member's ``codex login``, when its session's agent uses it.
CONTAINER_CODEX_LOGIN = "/opt/majordome-login/codex-auth.json"
# The note of which session a folder holds, and for whom: outside its workspace, so nothing
# that runs in the session can write it.
_NOTE = "session.json"
_CONTAINER_PREFIX = "majordome-runner-"
_IDENTITY_LABEL = "majordome.identity"


def session_dir(session_id: str) -> Path:
    safe = "".join(c if c.isalnum() or c in "-_" else "-" for c in session_id)[:80]
    return HOME / "sessions" / safe


def note_session(session_id: str, owner: str) -> None:
    folder = session_dir(session_id)
    _make_dir(folder)
    (folder / _NOTE).write_text(json.dumps({"session": session_id, "owner": owner}))


def local_sessions(owner: str) -> list[str]:
    """The sessions of ``owner`` this machine keeps a folder for."""
    held: list[str] = []
    for note in sorted((HOME / "sessions").glob(f"*/{_NOTE}")):
        try:
            data = json.loads(note.read_text())
        except (OSError, ValueError):
            continue
        if isinstance(data, dict) and data.get("owner") == owner and data.get("session"):
            held.append(str(data["session"]))
    return held


def _remove_folder(session_id: str) -> None:
    if session_id:
        shutil.rmtree(session_dir(session_id), ignore_errors=True)


def limit_from_environment(name: str, default: str) -> str:
    """A container limit; "0" (or empty) means none."""
    value = os.environ.get(name, default).strip()
    return "" if value == "0" else value


def container_limits() -> list[str]:
    """What a session's container may use. An agent's commands run there."""
    flags: list[str] = []
    if os.environ.get("MAJORDOME_RUNNER_NEW_PRIVILEGES", "") != "1":
        flags += ["--security-opt", "no-new-privileges"]
    for flag, name, default in (
        ("--pids-limit", "MAJORDOME_RUNNER_PIDS", "1024"),
        ("--memory", "MAJORDOME_RUNNER_MEMORY", "8g"),
        ("--cpus", "MAJORDOME_RUNNER_CPUS", ""),
    ):
        if value := limit_from_environment(name, default):
            flags += [flag, value]
    return flags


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

    async def prepare(self, session_id: str, login: str = "") -> None:
        await asyncio.to_thread(_make_dir, session_dir(session_id) / "workspace")

    async def forget(self, session_id: str) -> None:
        await asyncio.to_thread(_remove_folder, session_id)

    async def stop_idle(self, busy: set[str]) -> None:
        """Nothing keeps running for an idle session without a container."""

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
        # When each container was last asked for something; one found at start counts from then.
        self._used: dict[str, float] = {}
        self._since = time.monotonic()

    def local(self, session_id: str, text: str) -> str:
        return text

    @staticmethod
    def name(session_id: str) -> str:
        return _CONTAINER_PREFIX + session_dir(session_id).name

    async def _run(self, *args: str, limit_seconds: int = 600) -> dict[str, Any]:
        process = await asyncio.create_subprocess_exec(
            self.engine, *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
        )
        return await _collect(process, limit_seconds)

    async def prepare(self, session_id: str, login: str = "") -> None:
        """The session's container, made again when what it is made of changed (a new release's
        images, other limits, a sign-in its agent now needs)."""
        name = self.name(session_id)
        self._used[name] = time.monotonic()
        workspace = session_dir(session_id) / "workspace"
        await asyncio.to_thread(_make_dir, workspace)
        image = await self._image_id(self.image)
        volume = f"majordome-harness-tools-2-{(await self._image_id(self.tools_image))[:32]}"
        options = [
            *container_limits(),
            "-v", f"{workspace}:{SANDBOX_WORKSPACE}",
            "-v", f"{volume}:{SANDBOX_TOOLS}:ro",
        ]  # fmt: skip
        if login == "codex" and codex_login().is_file():
            # Writable: Codex renews its tokens in place, and the old ones stop working.
            options += ["-v", f"{codex_login()}:{CONTAINER_CODEX_LOGIN}"]
        identity = hashlib.sha256(json.dumps([image, options]).encode()).hexdigest()[:16]
        template = '{{.State.Running}} {{index .Config.Labels "' + _IDENTITY_LABEL + '"}}'
        state = await self._run("inspect", "-f", template, name)
        if state["exit_code"] == 0:
            running, _, made_as = state["stdout"].strip().partition(" ")
            if made_as == identity:
                if running != "true":
                    await self._run("start", name)
                return
            await self._run("rm", "-f", name)
        await self._ensure_tools(volume)
        created = await self._run(
            "run", "-d", "--name", name, "--label", f"{_IDENTITY_LABEL}={identity}", *options,
            "-w", SANDBOX_WORKSPACE, self.image, "sleep", "infinity",
        )  # fmt: skip
        if created["exit_code"] != 0:
            raise RuntimeError(
                f"Could not start the session's container: {created['stderr'][-500:]}"
            )

    async def _image_id(self, image: str) -> str:
        found = await self._run("image", "inspect", "-f", "{{.Id}}", image)
        if found["exit_code"] != 0:
            pulled = await self._run("pull", image)
            found = await self._run("image", "inspect", "-f", "{{.Id}}", image)
            if found["exit_code"] != 0:
                raise RuntimeError(f"Could not fetch {image}: {pulled['stderr'][-500:]}")
        return str(found["stdout"]).strip().split(":")[-1]

    async def _ensure_tools(self, volume: str) -> None:
        await self._run("volume", "create", volume)
        filled = await self._run(
            "run", "--rm", "--network", "none", "-v", f"{volume}:/target", self.tools_image,
            "sh", "-c", HARNESS_TOOLS_FILL,
        )  # fmt: skip
        if filled["exit_code"] != 0:
            raise RuntimeError(f"Could not fetch the harness tools: {filled['stderr'][-500:]}")

    async def forget(self, session_id: str) -> None:
        """Remove the session's container and folder."""
        if not session_id:
            return
        name = self.name(session_id)
        self._used.pop(name, None)
        made_from = await self._run("inspect", "-f", "{{.Image}}", name)
        # Never started again: its mounts may be gone (a Codex login after ``codex logout``),
        # and Docker makes a folder where a mounted file is missing.
        await self._run("rm", "-f", name)
        if made_from["exit_code"] == 0:
            # What the container wrote may belong to its own user: one like it removes it.
            workspace = session_dir(session_id) / "workspace"
            await self._run(
                "run", "--rm", "--network", "none", "-v", f"{workspace}:{SANDBOX_WORKSPACE}",
                made_from["stdout"].strip(),
                "find", SANDBOX_WORKSPACE, "-mindepth", "1", "-delete",
            )  # fmt: skip
        await asyncio.to_thread(_remove_folder, session_id)

    async def stop_idle(self, busy: set[str]) -> None:
        """Stop the containers of sessions nothing asked for in a while; the next turn starts
        them again (``MAJORDOME_RUNNER_IDLE_MINUTES``, 30 by default, 0 = never)."""
        minutes = float(limit_from_environment("MAJORDOME_RUNNER_IDLE_MINUTES", "30") or 0)
        if minutes <= 0:
            return
        listed = await self._run("ps", "--format", "{{.Names}}")
        mine = {
            _CONTAINER_PREFIX + folder.name
            for folder in await asyncio.to_thread(lambda: list((HOME / "sessions").glob("*")))
        }
        kept = {self.name(session_id) for session_id in busy}
        for name in set(listed["stdout"].split()) & mine - kept:
            if time.monotonic() - self._used.get(name, self._since) >= minutes * 60:
                await self._run("stop", "-t", "2", name)

    async def write_file(self, session_id: str, path: str, content: str, executable: bool) -> None:
        self._used[self.name(session_id)] = time.monotonic()
        # The workspace is this machine's folder: write it directly.
        await asyncio.to_thread(_write_in_workspace, session_id, path, content, executable)

    async def exec(
        self, session_id: str, command: str, workdir: str, limit_seconds: int
    ) -> dict[str, Any]:
        self._used[self.name(session_id)] = time.monotonic()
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
    except asyncio.TimeoutError:  # noqa: UP041 (distinct on Python 3.10)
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
    directory, name = _open_parent(session_id, path)
    try:
        _replace(directory, name, content.encode(), 0o755 if executable else 0o644)
    finally:
        os.close(directory)


def _open_parent(session_id: str, path: str) -> tuple[int, str]:
    """The open folder that holds the sandbox path ``path``, and the name in it."""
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
    except BaseException:
        os.close(directory)
        raise
    return directory, name


def link_in_workspace(session_id: str, path: str, target: str) -> None:
    """Make the sandbox path ``path`` a link to ``target``, with the care of a write."""
    directory, name = _open_parent(session_id, path)
    try:
        temporary = f".{secrets.token_hex(8)}.tmp"
        os.symlink(target, temporary, dir_fd=directory)
        os.rename(temporary, name, src_dir_fd=directory, dst_dir_fd=directory)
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
