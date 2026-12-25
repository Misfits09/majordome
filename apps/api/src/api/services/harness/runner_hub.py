"""The runners connected to this replica, and harness jobs over their WebSocket.

A runner keeps one outbound WebSocket to the platform (``/v1/runners/connect``). Over it the
platform opens jobs (one supervisor process per session), writes the files a CLI reads, runs
short commands (diffs, checkpoints) and relays the supervisor's stdio, as JSON messages:

* platform -> runner: ``prepare``, ``file.write``, ``exec``, ``job.open``, ``job.stdin``,
  ``job.eof``, ``job.close``; each request carries an ``id`` its answer repeats;
* runner -> platform: ``hello``, ``ping``, ``ok`` / ``error`` (answers), ``exec.result``,
  ``job.out`` (``stream``, base64 ``data``), ``job.exit``.

Paths are the sandbox's (``/workspace/...``, ``/opt/majordome-harness/...``): the runner maps
them onto its own folders, so the engine and adapters need not know where a CLI runs.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import itertools
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from specifications.interfaces.sandbox import ExecResult, ProcessChannel

logger = logging.getLogger(__name__)

REQUEST_TIMEOUT_SECONDS = 120.0
# The cluster control message that tells every replica a runner was removed.
RUNNER_REMOVED = "runner_removed"
REMOVED_REASON = "This runner was removed from your account."

Send = Callable[[dict[str, Any]], Awaitable[None]]


class RunnerGoneError(ConnectionError):
    """The runner disconnected while the platform needed it."""


@dataclass
class _Job:
    queue: asyncio.Queue[tuple[str, bytes]] = field(default_factory=asyncio.Queue)
    open: bool = True


class RunnerConnection:
    """One connected runner: requests, answers and the jobs it runs."""

    def __init__(self, runner_id: str, org_id: str, user_id: str, send: Send) -> None:
        self.runner_id = runner_id
        self.org_id = org_id
        self.user_id = user_id
        self._send = send
        self._ids = itertools.count(1)
        self._pending: dict[str, asyncio.Future[dict[str, Any]]] = {}
        self._jobs: dict[str, _Job] = {}
        self.closed = False
        self._gone = "The runner disconnected."
        # Set once the runner was removed: the replica then closes its socket.
        self.removed = asyncio.Event()

    async def request(
        self, message: dict[str, Any], wait_seconds: float = REQUEST_TIMEOUT_SECONDS
    ) -> dict[str, Any]:
        if self.closed:
            raise RunnerGoneError("The runner is offline.")
        request_id = f"r{next(self._ids)}"
        future: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        self._pending[request_id] = future
        try:
            await self._send({**message, "id": request_id})
            answer = await asyncio.wait_for(future, wait_seconds)
        finally:
            self._pending.pop(request_id, None)
        if answer.get("op") == "error":
            raise RuntimeError(str(answer.get("message") or "The runner refused the request."))
        return answer

    async def receive(self, message: dict[str, Any]) -> None:
        """Route one message from the runner."""
        if self.closed:
            return
        op = message.get("op")
        if op in ("ok", "error", "exec.result"):
            future = self._pending.get(str(message.get("id") or ""))
            if future is not None and not future.done():
                future.set_result(message)
            return
        job = self._jobs.get(str(message.get("job") or ""))
        if job is None:
            return
        if op == "job.out":
            data = base64.b64decode(str(message.get("data") or ""))
            stream = "stderr" if message.get("stream") == "stderr" else "stdout"
            await job.queue.put((stream, data))
        elif op == "job.exit":
            job.open = False
            await job.queue.put(("", b""))

    def close(self) -> None:
        if self.closed:
            return
        self.closed = True
        for future in self._pending.values():
            if not future.done():
                future.set_exception(RunnerGoneError(self._gone))
        for job in self._jobs.values():
            job.open = False
            # Read by the turn as the reason its program ended.
            job.queue.put_nowait(("stderr", self._gone.encode()))
            job.queue.put_nowait(("", b""))

    def remove(self) -> None:
        """The runner was removed: end its jobs now; nothing more goes to it or comes from it."""
        self._gone = REMOVED_REASON
        self.close()
        self.removed.set()

    async def open_job(
        self, session_id: str, argv: list[str], env: dict[str, str], workdir: str
    ) -> RunnerProcess:
        answer = await self.request(
            {"op": "job.open", "session": session_id, "argv": argv, "env": env, "workdir": workdir}
        )
        job_id = str(answer.get("job") or "")
        if not job_id:
            raise RuntimeError("The runner did not start the job.")
        self._jobs[job_id] = _Job()
        return RunnerProcess(self, job_id, self._jobs[job_id])

    async def send_job(self, message: dict[str, Any]) -> None:
        if self.closed:
            raise RunnerGoneError("The runner is offline.")
        await self._send(message)

    def forget_job(self, job_id: str) -> None:
        self._jobs.pop(job_id, None)


class RunnerProcess(ProcessChannel):
    """A supervisor process on the runner, as a ``ProcessChannel``."""

    def __init__(self, connection: RunnerConnection, job_id: str, job: _Job) -> None:
        self._connection = connection
        self._job_id = job_id
        self._job = job

    async def read(self) -> tuple[str, bytes]:
        return await self._job.queue.get()

    async def write(self, data: bytes) -> None:
        await self._connection.send_job(
            {"op": "job.stdin", "job": self._job_id, "data": base64.b64encode(data).decode()}
        )

    async def close_stdin(self) -> None:
        with contextlib.suppress(RunnerGoneError):
            await self._connection.send_job({"op": "job.eof", "job": self._job_id})

    async def close(self) -> None:
        with contextlib.suppress(RunnerGoneError):
            await self._connection.send_job({"op": "job.close", "job": self._job_id})
        self._connection.forget_job(self._job_id)


class RunnerHost:
    """``HarnessHostProtocol`` on a member's runner."""

    name = "runner"

    def __init__(
        self, connection: RunnerConnection, image: str = "", tools_image: str = ""
    ) -> None:
        self.connection = connection
        # What the runner's container runs (its container mode): the session's sandbox image and
        # the release's harness tools.
        self.image = image
        self.tools_image = tools_image

    async def prepare(self, session_id: str) -> None:
        await self.connection.request(
            {
                "op": "prepare",
                "session": session_id,
                "image": self.image,
                "tools_image": self.tools_image,
            },
            wait_seconds=900,
        )

    async def write_file(
        self, session_id: str, path: str, content: str, executable: bool = False
    ) -> None:
        await self.connection.request(
            {
                "op": "file.write",
                "session": session_id,
                "path": path,
                "content": content,
                "executable": executable,
            }
        )

    async def open(
        self, session_id: str, argv: list[str], env: dict[str, str], workdir: str
    ) -> ProcessChannel:
        return await self.connection.open_job(session_id, argv, env, workdir)

    async def exec(
        self, session_id: str, command: str, workdir: str, timeout_seconds: int
    ) -> ExecResult:
        answer = await self.connection.request(
            {
                "op": "exec",
                "session": session_id,
                "command": command,
                "workdir": workdir,
                "timeout": timeout_seconds,
            },
            wait_seconds=timeout_seconds + 30,
        )
        return ExecResult(
            exit_code=int(answer.get("exit_code") or 0),
            stdout=str(answer.get("stdout") or ""),
            stderr=str(answer.get("stderr") or ""),
            duration_ms=int(answer.get("duration_ms") or 0),
        )


class RunnerHub:
    """The runners connected to this replica, by runner id."""

    def __init__(self) -> None:
        self._connections: dict[str, RunnerConnection] = {}

    def attach(self, connection: RunnerConnection) -> None:
        previous = self._connections.get(connection.runner_id)
        if previous is not None:
            previous.close()
        self._connections[connection.runner_id] = connection

    def detach(self, connection: RunnerConnection) -> None:
        if self._connections.get(connection.runner_id) is connection:
            self._connections.pop(connection.runner_id, None)
        connection.close()

    def remove(self, runner_id: str) -> None:
        """Disconnect a removed runner, when this replica holds its socket."""
        connection = self._connections.pop(runner_id, None)
        if connection is not None:
            connection.remove()

    async def remove_everywhere(self, runner_id: str, bus: object) -> None:
        """Disconnect a removed runner on whichever replica holds it."""
        self.remove(runner_id)
        publish = getattr(bus, "publish_control", None)
        if publish is not None:
            await publish(RUNNER_REMOVED, {"runner_id": runner_id})

    def follow(self, bus: Any) -> None:
        """Act on the removals other replicas announce on the cluster bus."""

        async def removed(body: dict[str, Any]) -> None:
            self.remove(str(body.get("runner_id") or ""))

        bus.on_control(RUNNER_REMOVED, removed)

    def host_for(self, runner_id: str, image: str = "", tools_image: str = "") -> RunnerHost | None:
        connection = self._connections.get(runner_id)
        if connection is None or connection.closed:
            return None
        return RunnerHost(connection, image, tools_image)

    def connected(self) -> list[str]:
        return list(self._connections)


RUNNER_HUB = RunnerHub()
