"""The runner's connection to the platform and the jobs it runs (see ``runner_hub`` there)."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import logging
import shutil
import uuid
from pathlib import Path
from typing import Any

import websockets

from majordome_runner import __version__
from majordome_runner.credentials import codex_login, token_for
from majordome_runner.hosts import (
    CONTAINER_CODEX_LOGIN,
    ContainerHost,
    NativeHost,
    link_in_workspace,
    local_sessions,
    note_session,
)
from majordome_runner.link import RESUME_GRACE_SECONDS, Link

logger = logging.getLogger("majordome_runner")

PING_SECONDS = 20.0
# How long a stopped job may take at each step: more than the supervisor needs to end its CLI.
STOP_SECONDS = 10.0
# A connection that lasted this long was a good one: the next retry starts soon again.
SETTLED_SECONDS = 30.0
# How often the runner tidies up: idle containers, and the folders of deleted sessions.
SWEEP_SECONDS = 300.0
# How many sessions one message asks about.
REPORTED_SESSIONS = 500
# The platform's close code for a token it will not take again.
REFUSED_CODE = 4401
REFUSED_MESSAGE = (
    "The platform refused this runner's token: it is wrong, or the runner was removed. "
    "Add a runner again in Settings > Subscriptions & runners."
)
# The variable naming the descriptor Claude Code reads its subscription token from.
_CLAUDE_TOKEN_FD = "CLAUDE_CODE_OAUTH_TOKEN_FILE_DESCRIPTOR"

Host = ContainerHost | NativeHost


class Job:
    """One supervisor on this machine, its stdin relayed line by line from the platform."""

    def __init__(self, process: asyncio.subprocess.Process, session_id: str, host: Host) -> None:
        self.process = process
        self.session_id = session_id
        self.host = host
        self._pending = b""

    async def feed(self, data: bytes) -> None:
        self._pending += data
        while b"\n" in self._pending:
            line, self._pending = self._pending.split(b"\n", 1)
            for out in self._transform(line):
                await self._write(out)

    def _transform(self, line: bytes) -> list[bytes]:
        """A ``start`` frame gets this machine's paths and, when the platform sent no
        credential, the member's own sign-in from this machine (never sent to the platform)."""
        try:
            frame = json.loads(line)
        except ValueError:
            return [line]
        if not isinstance(frame, dict) or frame.get("t") != "start":
            return [line]
        sandbox_env = {k: str(v) for k, v in (frame.get("env") or {}).items()}
        frame["argv"] = [self.host.local(self.session_id, str(a)) for a in frame.get("argv") or []]
        frame["env"] = {k: self.host.local(self.session_id, v) for k, v in sandbox_env.items()}
        lines: list[bytes] = []
        program = Path(frame["argv"][0]).name if frame["argv"] else ""
        if program == "claude" and not frame.get("secret_fd_env"):
            token = token_for("claude")
            if token:
                lines.append(json.dumps({"t": "secret", "value": token}).encode())
                frame["secret_fd_env"] = _CLAUDE_TOKEN_FD
        if program == "codex":
            self._link_codex_login(sandbox_env.get("CODEX_HOME", ""))
        lines.append(json.dumps(frame).encode())
        return lines

    def _link_codex_login(self, codex_home: str) -> None:
        """Codex uses the member's own ``codex login`` (``auth.json``) on this machine: the file
        itself natively, its mount in the session's container."""
        source = codex_login()
        if not codex_home or not source.is_file():
            return
        target = CONTAINER_CODEX_LOGIN if isinstance(self.host, ContainerHost) else str(source)
        try:
            link_in_workspace(self.session_id, f"{codex_home}/auth.json", target)
        except (OSError, RuntimeError) as err:
            # The turn still starts: Codex then says it is not signed in.
            logger.warning("Could not give Codex your sign-in: %s", err)

    async def _write(self, line: bytes) -> None:
        stdin = self.process.stdin
        if stdin is None or stdin.is_closing():
            return
        stdin.write(line + b"\n")
        with contextlib.suppress(ConnectionError):
            await stdin.drain()

    def close_stdin(self) -> None:
        if self.process.stdin is not None and not self.process.stdin.is_closing():
            self.process.stdin.close()

    async def stop(self) -> None:
        # The CLI has a process group of its own: only its supervisor can stop it, which it
        # does at end of input. A signal comes after that, for one that did not.
        self.close_stdin()
        if await self._ended():
            return
        with contextlib.suppress(ProcessLookupError):
            self.process.terminate()
        if not await self._ended():
            with contextlib.suppress(ProcessLookupError):
                self.process.kill()

    async def _ended(self) -> bool:
        try:
            await asyncio.wait_for(self.process.wait(), STOP_SECONDS)
        except asyncio.TimeoutError:  # noqa: UP041 (distinct on Python 3.10)
            return False
        return True


class Runner:
    def __init__(self, url: str, token: str, host: Host) -> None:
        self.url = (
            url.rstrip("/").replace("https://", "wss://").replace("http://", "ws://")
            + "/v1/runners/connect"
        )
        self.token = token
        self.host = host
        self.jobs: dict[str, Job] = {}
        self._tasks: set[asyncio.Task[Any]] = set()
        self._send_lock = asyncio.Lock()
        self._ws: Any = None
        self._link = Link()
        # Set when the platform acknowledged something: a full link has room again.
        self._room = asyncio.Event()
        # The platform's name for this link ("": it cannot carry one over to a new connection).
        self._link_id = ""
        self._giving_up: asyncio.Task[Any] | None = None
        self._connected_at: float | None = None
        # Whose sessions this connection serves: this deployment and member.
        self._owner = ""

    def capabilities(self) -> dict[str, Any]:
        return {
            "claude": bool(shutil.which("claude")) or isinstance(self.host, ContainerHost),
            "codex": bool(shutil.which("codex")) or isinstance(self.host, ContainerHost),
            "claude_signed_in": token_for("claude") is not None,
            "codex_signed_in": codex_login().is_file(),
            # The platform asks the owner of a runner that does not say so to update it.
            "confined_writes": True,
        }

    async def run_forever(self) -> bool:
        """Serve until the platform refuses the runner (``False``)."""
        delay = 1.0
        sweeper = asyncio.ensure_future(self._sweep())
        try:
            while True:
                self._connected_at = None
                try:
                    await self.run_once()
                    delay = 1.0
                except PermissionError as err:
                    logger.error("%s", err)
                    return False
                except Exception as err:  # the platform restarted, the network dropped
                    if _close_code(err) == REFUSED_CODE:
                        logger.error(REFUSED_MESSAGE)
                        return False
                    if self._lasted():
                        delay = 1.0
                    logger.warning("Disconnected (%s); reconnecting in %.0fs", err, delay)
                await asyncio.sleep(delay)
                delay = min(delay * 2, 60.0)
        finally:
            sweeper.cancel()
            await self._give_up()

    def _lasted(self) -> bool:
        started = self._connected_at
        return (
            started is not None and asyncio.get_running_loop().time() - started >= SETTLED_SECONDS
        )

    async def run_once(self) -> None:
        async with websockets.connect(self.url, max_size=64 * 1024 * 1024) as ws:
            await ws.send(json.dumps(self._hello()))
            welcome = json.loads(await ws.recv())
            if welcome.get("op") != "welcome":
                raise PermissionError(
                    str(welcome.get("message") or "The platform refused this runner.")
                )
            logger.info(
                "Connected as %s (%s isolation)", welcome.get("runner"), self.host.isolation
            )
            pinger = asyncio.ensure_future(self._ping())
            try:
                # Inside the try: a connection lost while sending again arms the give-up timer.
                await self._take_over(ws, welcome)
                await self.report_sessions()
                async for raw in ws:
                    await self._incoming(json.loads(raw))
            finally:
                pinger.cancel()
                self._ws = None
                await self._lost()

    def _hello(self) -> dict[str, Any]:
        return {
            "op": "hello",
            "token": self.token,
            "version": __version__,
            "isolation": self.host.isolation,
            "capabilities": self.capabilities(),
            "resume": {"link": self._link_id, "received": self._link.received},
        }

    async def _take_over(self, ws: Any, welcome: dict[str, Any]) -> None:
        """Carry on over ``ws``: send again what the platform missed, or start afresh when it
        no longer holds this runner's jobs."""
        if self._giving_up is not None:
            self._giving_up.cancel()
            self._giving_up = None
        self._owner = f"{self.url} {welcome.get('owner') or ''}"
        if not (welcome.get("resumed") and welcome.get("link") == self._link_id):
            await self._give_up()
            self._link_id = str(welcome.get("link") or "")
        async with self._send_lock:
            self._acknowledged(welcome.get("received"))
            for message in self._link.kept():
                await ws.send(json.dumps(message))
            self._ws = ws
        self._connected_at = asyncio.get_running_loop().time()

    async def _lost(self) -> None:
        """The connection ended: jobs run on for a while, for the next one to take up."""
        if not self._link_id:
            await self._give_up()
        elif self._giving_up is None:

            async def later() -> None:
                await asyncio.sleep(RESUME_GRACE_SECONDS)
                self._giving_up = None
                logger.warning("The connection did not come back: stopping the running jobs")
                await self._give_up()

            self._giving_up = asyncio.ensure_future(later())

    async def _give_up(self) -> None:
        """Stop every job and forget the link."""
        jobs = list(self.jobs.values())
        self.jobs.clear()
        self._link, self._link_id = Link(), ""
        self._room.set()
        await asyncio.gather(*(job.stop() for job in jobs))

    async def _incoming(self, message: dict[str, Any]) -> None:
        op = message.get("op")
        if op in ("pong", "ack"):
            self._acknowledged(message.get("ack"))
        elif op == "forget":
            for session_id in message.get("sessions") or []:
                self._spawn(self.forget(str(session_id)))
        elif self._link.take(message):
            self._spawn(self.handle(message))
            if (ack := self._link.acknowledgement()) is not None:
                await self._control({"op": "ack", "ack": ack})

    def _acknowledged(self, seq: object) -> None:
        self._link.acknowledged(seq)
        self._room.set()

    async def _ping(self) -> None:
        while True:
            await asyncio.sleep(PING_SECONDS)
            await self._control({"op": "ping", "ack": self._link.received})

    async def _control(self, message: dict[str, Any]) -> None:
        """Send what belongs to this connection alone; lost with it."""
        async with self._send_lock:
            if self._ws is not None:
                with contextlib.suppress(websockets.ConnectionClosed):
                    await self._ws.send(json.dumps(message))

    def _spawn(self, coro: Any) -> None:
        task: asyncio.Task[Any] = asyncio.ensure_future(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def send(self, message: dict[str, Any]) -> None:
        """Send to the platform; without a connection it waits for the next one."""
        async with self._send_lock:
            if self._link_id:
                message = self._link.stamp(message)
            if self._ws is not None:
                with contextlib.suppress(websockets.ConnectionClosed):
                    await self._ws.send(json.dumps(message))

    # -- tidying up ---------------------------------------------------------------------

    async def report_sessions(self) -> None:
        """Ask the platform which of the sessions kept here were deleted."""
        held = await asyncio.to_thread(local_sessions, self._owner)
        for start in range(0, len(held), REPORTED_SESSIONS):
            batch = held[start : start + REPORTED_SESSIONS]
            await self._control({"op": "sessions", "sessions": batch})

    async def forget(self, session_id: str) -> None:
        """Remove a deleted session's jobs, container and folder."""
        for job in list(self.jobs.values()):
            if job.session_id == session_id:
                await job.stop()
        await self.host.forget(session_id)
        logger.info("Removed the deleted session %s", session_id)

    async def _sweep(self) -> None:
        while True:
            await asyncio.sleep(SWEEP_SECONDS)
            try:
                busy = {job.session_id for job in self.jobs.values()}
                await self.host.stop_idle(busy)
                await self.report_sessions()
            except Exception:
                logger.warning("Could not tidy up the runner's sessions", exc_info=True)

    # -- requests -------------------------------------------------------------------------

    async def handle(self, message: dict[str, Any]) -> None:
        op = str(message.get("op") or "")
        request_id = message.get("id")
        try:
            answer = await self._dispatch(op, message)
        except Exception as err:
            if request_id is not None:
                await self.send({"op": "error", "id": request_id, "message": str(err)})
            return
        if request_id is not None and answer is not None:
            await self.send({**answer, "id": request_id})

    async def _dispatch(self, op: str, message: dict[str, Any]) -> dict[str, Any] | None:
        session_id = str(message.get("session") or "")
        if op == "prepare":
            return await self._prepare(session_id, message)
        if op == "file.write":
            await self.host.write_file(
                session_id,
                str(message["path"]),
                str(message.get("content") or ""),
                bool(message.get("executable")),
            )
            return {"op": "ok"}
        if op == "exec":
            result = await self.host.exec(
                session_id,
                str(message["command"]),
                str(message.get("workdir") or "/workspace"),
                int(message.get("timeout") or 120),
            )
            return {"op": "exec.result", **result}
        if op == "job.open":
            return await self._open_job(session_id, message)
        job = self.jobs.get(str(message.get("job") or ""))
        if job is None:
            return None
        if op == "job.stdin":
            await job.feed(base64.b64decode(str(message.get("data") or "")))
        elif op == "job.eof":
            job.close_stdin()
        elif op == "job.close":
            await job.stop()
        return None

    async def _prepare(self, session_id: str, message: dict[str, Any]) -> dict[str, Any]:
        if isinstance(self.host, ContainerHost):
            self.host.image = str(message.get("image") or self.host.image)
            self.host.tools_image = str(message.get("tools_image") or self.host.tools_image)
        await asyncio.to_thread(note_session, session_id, self._owner)
        await self.host.prepare(session_id, login=str(message.get("login") or ""))
        return {"op": "ok"}

    async def _open_job(self, session_id: str, message: dict[str, Any]) -> dict[str, Any]:
        argv = [str(a) for a in message.get("argv") or []]
        env = {str(k): str(v) for k, v in (message.get("env") or {}).items()}
        process = await self.host.spawn(
            session_id, argv, env, str(message.get("workdir") or "/workspace")
        )
        job_id = f"job_{uuid.uuid4().hex[:12]}"
        job = Job(process, session_id, self.host)
        self.jobs[job_id] = job
        self._spawn(self._pump(job_id, job, "stdout"))
        self._spawn(self._pump(job_id, job, "stderr"))
        return {"op": "ok", "job": job_id}

    async def _pump(self, job_id: str, job: Job, stream: str) -> None:
        reader = job.process.stdout if stream == "stdout" else job.process.stderr
        assert reader is not None
        while chunk := await reader.read(65536):
            await self.send(
                {
                    "op": "job.out",
                    "job": job_id,
                    "stream": stream,
                    "data": base64.b64encode(chunk).decode(),
                }
            )
            # Too much waits for the platform: leave the rest in the program's pipe.
            while self._link.full and job_id in self.jobs:
                self._room.clear()
                await self._room.wait()
        if stream == "stdout":
            code = await job.process.wait()
            if self.jobs.pop(job_id, None) is not None:
                await self.send({"op": "job.exit", "job": job_id, "code": code})


def _close_code(err: BaseException) -> int | None:
    """The code the platform closed the connection with, when it did."""
    received = getattr(err, "rcvd", None)
    return getattr(received, "code", None)
