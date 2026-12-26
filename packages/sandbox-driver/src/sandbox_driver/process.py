"""Long-lived processes with their stdin open (``SandboxDriverProtocol.open_process``).

The terminal (``pty.py``) shares one TTY between stdout and stderr and echoes input; a process
channel has no terminal, so a program can speak a line protocol over stdin and stdout (the
external-harness supervisor does) while its stderr stays apart.
"""

from __future__ import annotations

import asyncio
import contextlib
import shlex
import socket
import struct
from typing import Any

from sandbox_driver.blocking import run_blocking
from sandbox_driver.channel_processes import ChannelProcesses
from specifications.interfaces.sandbox import ProcessChannel

# Docker multiplexes a non-TTY exec's streams: an 8-byte header (stream, 0, 0, 0, size) per chunk.
_DOCKER_HEADER = 8
_DOCKER_STREAMS = {1: "stdout", 2: "stderr"}
# Kubernetes exec WebSocket channels (v4): 0 stdin, 1 stdout, 2 stderr, 3 status.
_K8S_STDIN = b"\x00"
_K8S_STREAMS = {1: "stdout", 2: "stderr"}
_K8S_STATUS = 3


def shell_command(argv: list[str], workdir: str, env: dict[str, str], prelude: str = "") -> str:
    """``argv`` as one ``sh -c`` line: change to ``workdir``, export ``env``, then exec."""
    exports = "".join(f"export {name}={shlex.quote(value)}; " for name, value in env.items())
    return f"cd {shlex.quote(workdir)} && {prelude}{exports}exec {shlex.join(argv)}"


class DockerProcess(ProcessChannel):
    """A Docker exec with stdin attached and no TTY, over its raw socket."""

    def __init__(
        self,
        client: Any,
        exec_id: str,
        sock: socket.socket,
        processes: ChannelProcesses | None = None,
    ) -> None:
        self._processes = processes
        self._client = client
        self._exec_id = exec_id
        self._sock = sock
        self._buffer = b""

    async def _recv(self, count: int) -> bytes:
        loop = asyncio.get_running_loop()
        while len(self._buffer) < count:
            try:
                chunk = await loop.sock_recv(self._sock, 65536)
            except (OSError, ConnectionError):
                chunk = b""
            if not chunk:
                return b""
            self._buffer += chunk
        data, self._buffer = self._buffer[:count], self._buffer[count:]
        return data

    async def read(self) -> tuple[str, bytes]:
        while True:
            header = await self._recv(_DOCKER_HEADER)
            if len(header) < _DOCKER_HEADER:
                return "", b""
            stream, size = header[0], struct.unpack(">I", header[4:8])[0]
            payload = await self._recv(size) if size else b""
            if size and not payload:
                return "", b""
            if stream in _DOCKER_STREAMS and payload:
                return _DOCKER_STREAMS[stream], payload

    async def write(self, data: bytes) -> None:
        await asyncio.get_running_loop().sock_sendall(self._sock, data)

    async def close_stdin(self) -> None:
        with contextlib.suppress(OSError):
            self._sock.shutdown(socket.SHUT_WR)

    async def close(self) -> None:
        processes, self._processes = self._processes, None
        if processes is not None:
            await processes.end()
        with contextlib.suppress(Exception):
            self._sock.close()

    @classmethod
    async def start(
        cls,
        client: Any,
        container_id: str,
        command: str,
        env: dict[str, str],
        processes: ChannelProcesses | None = None,
    ) -> DockerProcess:
        def _start() -> tuple[str, socket.socket]:
            exec_instance = client.api.exec_create(
                container_id,
                cmd=["/bin/sh", "-c", command],
                environment=env or None,
                stdin=True,
                stdout=True,
                stderr=True,
                tty=False,
            )
            exec_id = str(exec_instance["Id"])
            stream = client.api.exec_start(exec_id, detach=False, tty=False, socket=True)
            raw = getattr(stream, "_sock", stream)
            raw.setblocking(False)
            return exec_id, raw

        exec_id, raw = await run_blocking(_start)
        return cls(client, exec_id, raw, processes)


class K8sProcess(ProcessChannel):
    """A Kubernetes exec without a TTY over the channel-prefixed WebSocket."""

    def __init__(self, ws: Any, processes: ChannelProcesses | None = None) -> None:
        self._processes = processes
        self._ws = ws
        self._ended = False

    async def read(self) -> tuple[str, bytes]:
        while not self._ended:
            message = await self._ws.receive()
            kind = getattr(getattr(message, "type", None), "name", "")
            if kind in ("CLOSE", "CLOSING", "CLOSED", "ERROR"):
                break
            raw = getattr(message, "data", None)
            if not raw:
                continue
            payload = raw.encode() if isinstance(raw, str) else bytes(raw)
            channel, body = payload[0], payload[1:]
            if channel in _K8S_STREAMS and body:
                return _K8S_STREAMS[channel], body
            if channel == _K8S_STATUS:
                break
        self._ended = True
        return "", b""

    async def write(self, data: bytes) -> None:
        await self._ws.send_bytes(_K8S_STDIN + data)

    async def close_stdin(self) -> None:
        # The v4 exec protocol cannot half-close stdin; the supervisor ends on its ``close``
        # frame, and closing the socket ends the exec.
        return None

    async def close(self) -> None:
        self._ended = True
        processes, self._processes = self._processes, None
        if processes is not None:
            await processes.end()
        with contextlib.suppress(Exception):
            await self._ws.close()


class LocalProcess(ProcessChannel):
    """A local subprocess (the fake driver's processes, for tests and the stub stack)."""

    def __init__(self, process: asyncio.subprocess.Process) -> None:
        self._process = process
        self._queue: asyncio.Queue[tuple[str, bytes]] = asyncio.Queue()
        self._open = 2
        self._pumps = [
            asyncio.create_task(self._pump("stdout", process.stdout)),
            asyncio.create_task(self._pump("stderr", process.stderr)),
        ]

    async def _pump(self, name: str, stream: asyncio.StreamReader | None) -> None:
        if stream is not None:
            while chunk := await stream.read(65536):
                await self._queue.put((name, chunk))
        self._open -= 1
        if self._open == 0:
            await self._process.wait()
            await self._queue.put(("", b""))

    async def read(self) -> tuple[str, bytes]:
        return await self._queue.get()

    async def write(self, data: bytes) -> None:
        stdin = self._process.stdin
        if stdin is None or stdin.is_closing():
            raise ConnectionError("The process's stdin is closed.")
        stdin.write(data)
        await stdin.drain()

    async def close_stdin(self) -> None:
        stdin = self._process.stdin
        if stdin is not None and not stdin.is_closing():
            stdin.close()

    async def close(self) -> None:
        await self.close_stdin()
        if self._process.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                self._process.terminate()
            try:
                await asyncio.wait_for(self._process.wait(), 5)
            except TimeoutError:
                with contextlib.suppress(ProcessLookupError):
                    self._process.kill()
        for pump in self._pumps:
            pump.cancel()

    @classmethod
    async def start(cls, argv: list[str], env: dict[str, str], workdir: str) -> LocalProcess:
        process = await asyncio.create_subprocess_exec(
            *argv,
            cwd=workdir,
            env=env,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        return cls(process)
