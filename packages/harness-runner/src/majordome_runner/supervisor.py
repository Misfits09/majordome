"""majordome-harness: the supervisor that runs an external harness CLI for Majordome.

It runs inside a session's sandbox (from the read-only harness tools image) or on a member's
runner, and talks to the platform over its own stdin and stdout in newline-delimited JSON
frames (``SupervisorFrame`` in ``specifications/interfaces/harness.py``):

* the CLI's protocol (stream-json for Claude Code, JSON-RPC for Codex), one line per frame;
* the MCP tunnel: the CLI starts ``majordome-harness mcp --socket <path>`` as its MCP server, which
  connects back here, and that connection's JSON-RPC lines travel as ``mcp`` frames. The socket
  carries the turn's tools and the member's identity, so only one connection is taken, and only
  from a process the CLI itself started: nothing else in the session may call a tool;
* control: the credential, start, signals, close.

The credential arrives in a ``secret`` frame and reaches the CLI through a pipe whose read end
is named by a ``*_FILE_DESCRIPTOR`` variable: it is never put in an environment variable,
an argument or a file, so the commands the agent runs cannot read it. Standard library only,
Python 3.10+, so it runs from the tools image on any sandbox image.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import os
import shutil
import signal
import socket
import struct
import subprocess
import sys
from typing import Any

VERSION = "1"
# A CLI line or a frame may be large (a whole tool result); beyond this it is dropped, not cut.
MAX_LINE = 32 * 1024 * 1024
MAX_STDERR = 8_000
STOP_GRACE_SECONDS = 5.0
# Claude Code's subprocess scrub needs bubblewrap on Linux and refuses to start without it.
SCRUB_ENV = "CLAUDE_CODE_SUBPROCESS_ENV_SCRUB"
BWRAP_PROBE_SECONDS = 5.0
_bwrap_usable: bool | None = None
# macOS names the peer of a Unix socket through these (no constant in the socket module).
_SOL_LOCAL, _LOCAL_PEERPID = 0, 0x002
# How many bubblewrap processes may stand between the CLI and the MCP client it starts (the
# scrub above runs what the CLI starts inside one).
_WRAPPERS = 4


async def bwrap_usable() -> bool:
    """Whether bubblewrap can make a sandbox here: it needs user namespaces, which container
    runtimes' default seccomp profiles deny. Probed once per supervisor."""
    global _bwrap_usable
    if _bwrap_usable is None:
        _bwrap_usable = await _probe_bwrap()
    return _bwrap_usable


async def _probe_bwrap() -> bool:
    bwrap = shutil.which("bwrap")
    if bwrap is None:
        return False
    try:
        probe = await asyncio.create_subprocess_exec(
            bwrap,
            "--ro-bind",
            "/",
            "/",
            "true",
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
    except OSError:
        return False
    try:
        return await asyncio.wait_for(probe.wait(), BWRAP_PROBE_SECONDS) == 0
    # Python 3.10 (the oldest the supervisor runs on) has a separate asyncio.TimeoutError.
    except asyncio.TimeoutError:  # noqa: UP041
        probe.kill()
        return False


async def with_usable_scrub(env: dict[str, str]) -> dict[str, str]:
    """``env`` with Claude Code's scrub off where bubblewrap cannot run.

    Off loses only Claude Code's own layer: the credential still reaches the CLI on a pipe,
    never in the environment its commands inherit; whether they could read the CLI's memory
    then rests on the host's ptrace policy (Yama ``ptrace_scope`` 1 forbids it).
    """
    if env.get(SCRUB_ENV) != "1" or not sys.platform.startswith("linux"):
        return env
    if await bwrap_usable():
        return env
    return {**env, SCRUB_ENV: "0"}


def peer_pid(connection: Any) -> int | None:
    """The process at the other end of a Unix socket, as the kernel knows it."""
    try:
        if sys.platform.startswith("linux"):
            size = struct.calcsize("3i")
            raw = connection.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, size)
            return int(struct.unpack("3i", raw)[0])
        if sys.platform == "darwin":
            return int(connection.getsockopt(_SOL_LOCAL, _LOCAL_PEERPID))
    except OSError:
        return None
    return None


def parent_of(pid: int) -> tuple[int, str] | None:
    """The parent of ``pid`` and that parent's program name."""
    try:
        if sys.platform.startswith("linux"):
            parent = int(_stat_fields(pid)[1])
            with open(f"/proc/{parent}/comm") as handle:
                return parent, handle.read().strip()
        found = subprocess.run(
            ["/bin/ps", "-o", "ppid=", "-p", str(pid)], capture_output=True, text=True, timeout=5
        )
        return int(found.stdout.strip()), ""
    except (OSError, ValueError, IndexError, subprocess.SubprocessError):
        return None


def _stat_fields(pid: int) -> list[str]:
    """``/proc/<pid>/stat`` after the program name, which may itself hold spaces."""
    with open(f"/proc/{pid}/stat") as handle:
        return handle.read().rsplit(")", 1)[1].split()


def program_of(pid: int) -> str:
    """The name of the executable ``pid`` runs, ``""`` when it cannot be read."""
    try:
        if sys.platform.startswith("linux"):
            return os.path.basename(os.readlink(f"/proc/{pid}/exe"))
        found = subprocess.run(
            ["/bin/ps", "-o", "comm=", "-p", str(pid)], capture_output=True, text=True, timeout=5
        )
        return os.path.basename(found.stdout.strip())
    except (OSError, subprocess.SubprocessError):
        return ""


def is_launcher(command: str, pid: int) -> bool:
    """Whether the process started as ``command`` only launched the CLI: npm's ``codex`` is a
    Node script that runs the real program as its one child, except on a Node recent enough to
    become it (``process.execve``)."""
    return os.path.basename(command) == "codex" and program_of(pid) in ("node", "nodejs")


def started_by(pid: int, cli_pid: int, launched: bool = False) -> bool:
    """Whether the CLI started ``pid`` itself (through bubblewrap, at most). A command the
    agent runs has a shell between it and the CLI; anything else is no child of it at all.
    ``launched``: ``cli_pid`` is a launcher, and the CLI is its child."""
    for _ in range(_WRAPPERS + 1):
        found = parent_of(pid)
        if found is None:
            return False
        pid, name = found
        if pid == cli_pid:
            return True
        if name != "bwrap":
            launcher = parent_of(pid) if launched else None
            return launcher is not None and launcher[0] == cli_pid
    return False


class FrameWriter:
    """Writes frames to stdout, one whole line at a time, from any task."""

    def __init__(self, stream: Any) -> None:
        self._stream = stream
        self._lock = asyncio.Lock()

    async def send(self, frame: dict[str, Any]) -> None:
        line = json.dumps(frame, separators=(",", ":")) + "\n"
        async with self._lock:
            self._stream.write(line.encode())
            self._stream.flush()


async def _stdin_reader() -> asyncio.StreamReader:
    loop = asyncio.get_running_loop()
    reader = asyncio.StreamReader(limit=MAX_LINE)
    await loop.connect_read_pipe(lambda: asyncio.StreamReaderProtocol(reader), sys.stdin)
    return reader


async def _read_line(reader: asyncio.StreamReader) -> bytes | None:
    """The next line without its newline; ``None`` at the end. A line over the limit is
    skipped whole and reported as ``b"\\x00"``."""
    try:
        line = await reader.readuntil(b"\n")
    except asyncio.IncompleteReadError as err:
        return err.partial or None
    except asyncio.LimitOverrunError as err:
        # Discard the oversized line up to and including its newline.
        await reader.readexactly(err.consumed)
        with contextlib.suppress(asyncio.IncompleteReadError, asyncio.LimitOverrunError):
            await reader.readuntil(b"\n")
        return b"\x00"
    return line.rstrip(b"\n")


class Supervisor:
    def __init__(self, out: FrameWriter) -> None:
        self.out = out
        self.secret: str | None = None
        self.cli: asyncio.subprocess.Process | None = None
        self.server: asyncio.AbstractServer | None = None
        self.conns: dict[int, asyncio.StreamWriter] = {}
        self.next_conn = 1
        self.any_peer = False
        self.cli_running = asyncio.Event()
        self.command = ""
        self.tasks: set[asyncio.Task[None]] = set()
        self.stderr_tail = ""

    def _spawn(self, coro: Any) -> None:
        task: asyncio.Task[None] = asyncio.ensure_future(coro)
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)

    async def start(self, frame: dict[str, Any]) -> None:
        if self.cli is not None:
            await self.out.send({"t": "error", "message": "the CLI is already running"})
            return
        self.any_peer = bool(frame.get("mcp_any_peer"))
        if frame.get("mcp_socket"):
            try:
                await self._serve_mcp(str(frame["mcp_socket"]))
            except OSError as err:
                await self.out.send({"t": "error", "message": f"cannot open the MCP socket: {err}"})
                await self.out.send({"t": "exit", "code": 126})
                return
        env = dict(os.environ)
        env.update({str(k): str(v) for k, v in (frame.get("env") or {}).items()})
        env = await with_usable_scrub(env)
        pass_fds: tuple[int, ...] = ()
        secret_env = str(frame.get("secret_fd_env") or "")
        read_end = -1
        if secret_env and self.secret is not None:
            read_end, write_end = os.pipe()
            os.write(write_end, self.secret.encode())
            os.close(write_end)
            os.set_inheritable(read_end, True)
            env[secret_env] = str(read_end)
            pass_fds = (read_end,)
        # The secret is in the pipe now: nothing here keeps it.
        self.secret = None
        argv = [str(a) for a in frame.get("argv") or []]
        self.command = argv[0] if argv else ""
        try:
            self.cli = await asyncio.create_subprocess_exec(
                *argv,
                cwd=str(frame.get("cwd") or os.getcwd()),
                env=env,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                limit=MAX_LINE,
                pass_fds=pass_fds,
                start_new_session=True,
            )
        except OSError as err:
            await self.out.send({"t": "error", "message": f"cannot start the CLI: {err}"})
            await self.out.send({"t": "exit", "code": 127})
            return
        finally:
            if read_end >= 0:
                os.close(read_end)
        self.cli_running.set()
        self._spawn(self._pump_stdout())
        self._spawn(self._pump_stderr())
        self._spawn(self._wait_exit())

    async def _pump_stdout(self) -> None:
        assert self.cli is not None and self.cli.stdout is not None
        while True:
            line = await _read_line(self.cli.stdout)
            if line is None:
                return
            if line == b"\x00":
                await self.out.send({"t": "error", "message": "a CLI line exceeded the limit"})
                continue
            await self.out.send({"t": "cli", "data": line.decode("utf-8", errors="replace")})

    async def _pump_stderr(self) -> None:
        assert self.cli is not None and self.cli.stderr is not None
        while True:
            chunk = await self.cli.stderr.read(4096)
            if not chunk:
                return
            text = chunk.decode("utf-8", errors="replace")
            self.stderr_tail = (self.stderr_tail + text)[-MAX_STDERR:]
            await self.out.send({"t": "stderr", "data": text[-MAX_STDERR:]})

    async def _wait_exit(self) -> None:
        assert self.cli is not None
        code = await self.cli.wait()
        # Let the output pumps drain before announcing the end.
        await asyncio.sleep(0.05)
        await self.out.send({"t": "exit", "code": code})

    async def _serve_mcp(self, path: str) -> None:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(path)
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        self.server = await asyncio.start_unix_server(self._on_mcp, path=path, limit=MAX_LINE)
        os.chmod(path, 0o600)

    async def _refusal(self, writer: asyncio.StreamWriter) -> str:
        """Why this connection gets no tools, or ``""``."""
        if self.any_peer:
            return ""
        # The CLI may connect before this process has noted that it started.
        await self.cli_running.wait()
        connection = writer.get_extra_info("socket")
        pid = None if connection is None else peer_pid(connection)
        if pid is None or self.cli is None:
            return "its process could not be identified"
        launched = await asyncio.to_thread(is_launcher, self.command, self.cli.pid)
        if not await asyncio.to_thread(started_by, pid, self.cli.pid, launched):
            return f"process {pid} was not started by the CLI"
        if self.next_conn > 1:
            return f"process {pid} asked for a second connection"
        return ""

    async def _on_mcp(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        if refused := await self._refusal(writer):
            await self.out.send({"t": "mcp_refused", "reason": refused})
            writer.close()
            return
        conn = self.next_conn
        self.next_conn += 1
        self.conns[conn] = writer
        await self.out.send({"t": "mcp_open", "conn": conn})
        try:
            while True:
                line = await _read_line(reader)
                if line is None:
                    break
                if line != b"\x00":
                    await self.out.send(
                        {"t": "mcp", "conn": conn, "data": line.decode("utf-8", errors="replace")}
                    )
        finally:
            self.conns.pop(conn, None)
            await self.out.send({"t": "mcp_close", "conn": conn})
            with contextlib.suppress(Exception):
                writer.close()

    async def to_cli(self, data: str) -> None:
        if self.cli is None or self.cli.stdin is None or self.cli.stdin.is_closing():
            return
        # Not drained: a CLI may read a large message only once its MCP server answered, and
        # that answer is a later frame of the loop that would be waiting here.
        self.cli.stdin.write(data.encode() + b"\n")

    async def to_mcp(self, conn: int, data: str) -> None:
        writer = self.conns.get(conn)
        if writer is None:
            return
        writer.write(data.encode() + b"\n")
        with contextlib.suppress(ConnectionError):
            await writer.drain()

    def signal_cli(self, name: str) -> None:
        if self.cli is None or self.cli.returncode is not None:
            return
        signum = {"INT": signal.SIGINT, "TERM": signal.SIGTERM, "KILL": signal.SIGKILL}.get(name)
        if signum is not None:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(self.cli.pid, signum)

    async def stop(self) -> None:
        if self.cli is not None and self.cli.returncode is None:
            if self.cli.stdin is not None:
                with contextlib.suppress(Exception):
                    self.cli.stdin.close()
            self.signal_cli("TERM")
            try:
                await asyncio.wait_for(self.cli.wait(), STOP_GRACE_SECONDS)
            except asyncio.TimeoutError:  # noqa: UP041 (distinct on Python 3.10)
                self.signal_cli("KILL")
                with contextlib.suppress(Exception):
                    await self.cli.wait()
        if self.server is not None:
            self.server.close()

    async def handle(self, frame: dict[str, Any]) -> bool:
        """Act on one frame from the platform; False once the platform asked to close."""
        kind = frame.get("t")
        if kind == "secret":
            self.secret = str(frame.get("value") or "")
        elif kind == "start":
            await self.start(frame)
        elif kind == "stdin":
            await self.to_cli(str(frame.get("data") or ""))
        elif kind == "eof":
            if self.cli is not None and self.cli.stdin is not None:
                self.cli.stdin.close()
        elif kind == "signal":
            self.signal_cli(str(frame.get("name") or "INT"))
        elif kind == "mcp":
            await self.to_mcp(int(frame.get("conn") or 0), str(frame.get("data") or ""))
        elif kind == "close":
            return False
        return True


async def serve() -> int:
    out = FrameWriter(sys.stdout.buffer)
    supervisor = Supervisor(out)
    reader = await _stdin_reader()
    await out.send({"t": "ready", "version": VERSION})
    frames = asyncio.ensure_future(_serve_frames(reader, supervisor, out))
    # Being told to end must stop the CLI too, which no signal to this process reaches.
    for signum in (signal.SIGTERM, signal.SIGHUP):
        asyncio.get_running_loop().add_signal_handler(signum, frames.cancel)
    try:
        with contextlib.suppress(asyncio.CancelledError):
            await frames
    finally:
        await supervisor.stop()
    return 0


async def _serve_frames(
    reader: asyncio.StreamReader, supervisor: Supervisor, out: FrameWriter
) -> None:
    while True:
        line = await _read_line(reader)
        if line is None:
            return
        if line in (b"", b"\x00"):
            continue
        try:
            frame = json.loads(line)
        except ValueError:
            await out.send({"t": "error", "message": "unreadable frame"})
            continue
        if not await supervisor.handle(frame):
            return


async def mcp_client(socket_path: str) -> int:
    """Relay the CLI's MCP stdio to the supervisor's socket (``majordome-harness mcp``)."""
    reader, writer = await asyncio.open_unix_connection(socket_path, limit=MAX_LINE)
    stdin = await _stdin_reader()
    stdout = sys.stdout.buffer

    async def upstream() -> None:
        while True:
            line = await _read_line(stdin)
            if line is None:
                break
            if line != b"\x00":
                writer.write(line + b"\n")
                await writer.drain()
        writer.close()

    async def downstream() -> None:
        while True:
            line = await _read_line(reader)
            if line is None:
                break
            if line != b"\x00":
                stdout.write(line + b"\n")
                stdout.flush()

    up = asyncio.ensure_future(upstream())
    await downstream()
    up.cancel()
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="majordome-harness")
    parser.add_argument("--version", action="store_true")
    sub = parser.add_subparsers(dest="command")
    sub.add_parser("serve")
    mcp = sub.add_parser("mcp")
    mcp.add_argument("--socket", required=True)
    args = parser.parse_args(argv)
    if args.version:
        print(VERSION)
        return 0
    if args.command == "mcp":
        return asyncio.run(mcp_client(args.socket))
    return asyncio.run(serve())


if __name__ == "__main__":
    sys.exit(main())
