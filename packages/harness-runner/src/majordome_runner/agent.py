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
from majordome_runner.credentials import token_for
from majordome_runner.hosts import ContainerHost, NativeHost, session_dir

logger = logging.getLogger("majordome_runner")

PING_SECONDS = 20.0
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
        credential, the member's own token from this machine (never sent to the platform)."""
        try:
            frame = json.loads(line)
        except ValueError:
            return [line]
        if not isinstance(frame, dict) or frame.get("t") != "start":
            return [line]
        frame["argv"] = [self.host.local(self.session_id, str(a)) for a in frame.get("argv") or []]
        frame["env"] = {
            k: self.host.local(self.session_id, str(v)) for k, v in (frame.get("env") or {}).items()
        }
        lines: list[bytes] = []
        program = Path(frame["argv"][0]).name if frame["argv"] else ""
        if program == "claude" and not frame.get("secret_fd_env"):
            token = token_for("claude")
            if token:
                lines.append(json.dumps({"t": "secret", "value": token}).encode())
                frame["secret_fd_env"] = _CLAUDE_TOKEN_FD
        if program == "codex":
            self._link_codex_login(frame["env"])
        lines.append(json.dumps(frame).encode())
        return lines

    def _link_codex_login(self, env: dict[str, str]) -> None:
        """Codex uses the member's own ``codex login`` (``~/.codex/auth.json``) on this machine."""
        source = Path.home() / ".codex" / "auth.json"
        home = env.get("CODEX_HOME")
        if not home or not source.exists() or isinstance(self.host, ContainerHost):
            return
        target = Path(home) / "auth.json"
        target.parent.mkdir(parents=True, exist_ok=True)
        if not target.exists():
            target.symlink_to(source)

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
        self.close_stdin()
        if self.process.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                self.process.terminate()
            try:
                await asyncio.wait_for(self.process.wait(), 5)
            except TimeoutError:
                with contextlib.suppress(ProcessLookupError):
                    self.process.kill()


class Runner:
    def __init__(self, url: str, token: str, host: Host) -> None:
        self.url = (
            url.rstrip("/").replace("https://", "wss://").replace("http://", "ws://")
            + "/v1/runners/connect"
        )
        self.token = token
        self.host = host
        self.jobs: dict[str, Job] = {}
        self._tasks: set[asyncio.Task[None]] = set()
        self._send_lock = asyncio.Lock()
        self._ws: Any = None

    def capabilities(self) -> dict[str, Any]:
        return {
            "claude": bool(shutil.which("claude")) or isinstance(self.host, ContainerHost),
            "codex": bool(shutil.which("codex")) or isinstance(self.host, ContainerHost),
            "claude_signed_in": token_for("claude") is not None,
            # The platform asks the owner of a runner that does not say so to update it.
            "confined_writes": True,
        }

    async def run_forever(self) -> None:
        delay = 1.0
        while True:
            try:
                await self.run_once()
                delay = 1.0
            except PermissionError as err:
                logger.error("%s", err)
                return
            except Exception as err:  # the platform restarted, the network dropped
                logger.warning("Disconnected (%s); reconnecting in %.0fs", err, delay)
            await asyncio.sleep(delay)
            delay = min(delay * 2, 60.0)

    async def run_once(self) -> None:
        async with websockets.connect(self.url, max_size=64 * 1024 * 1024) as ws:
            self._ws = ws
            await self.send(
                {
                    "op": "hello",
                    "token": self.token,
                    "version": __version__,
                    "isolation": self.host.isolation,
                    "capabilities": self.capabilities(),
                }
            )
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
                async for raw in ws:
                    self._spawn(self.handle(json.loads(raw)))
            finally:
                pinger.cancel()
                for job in list(self.jobs.values()):
                    await job.stop()
                self.jobs.clear()

    async def _ping(self) -> None:
        while True:
            await asyncio.sleep(PING_SECONDS)
            await self.send({"op": "ping"})

    def _spawn(self, coro: Any) -> None:
        task: asyncio.Task[None] = asyncio.ensure_future(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def send(self, message: dict[str, Any]) -> None:
        async with self._send_lock:
            await self._ws.send(json.dumps(message))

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
            if isinstance(self.host, ContainerHost):
                self.host.image = str(message.get("image") or self.host.image)
                self.host.tools_image = str(message.get("tools_image") or self.host.tools_image)
            await self.host.prepare(session_id)
            return {"op": "ok"}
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
        if stream == "stdout":
            code = await job.process.wait()
            self.jobs.pop(job_id, None)
            await self.send({"op": "job.exit", "job": job_id, "code": code})


def forget_session(session_id: str) -> None:
    """Remove a session's local folder (the platform released it)."""
    shutil.rmtree(session_dir(session_id), ignore_errors=True)
