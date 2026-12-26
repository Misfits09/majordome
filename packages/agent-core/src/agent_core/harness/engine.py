"""Runs a turn through an external harness CLI (Claude Code, Codex).

One supervisor process per session stays warm between turns while the conversation is active
(``idle_seconds``), so a follow-up skips the sandbox start, the CLI start and the session load.
Each turn rebinds the process to its own context: the frames it reads are handled in the turn's
task, so the bridge's tool calls run with that turn's gates, callbacks and events.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import shlex
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any, cast

from llm_gateway.pricing import estimate_cost_usd

from agent_core.context import ExecutionContext, current_execution_ctx
from agent_core.harness.bridge import McpBridge
from agent_core.harness.channel import SupervisorChannel
from agent_core.harness.claude import ClaudeCodeAdapter
from agent_core.harness.cli_tools import PlatformCall
from agent_core.harness.codex import CodexAdapter
from agent_core.harness.protocol import CliAdapter, StepUsage, TurnEnd
from agent_core.harness.workspace_diff import RunCommand, file_diff
from agent_core.notes import automatic_turn_prompt
from agent_core.tools.registry import ToolRegistry
from specifications.interfaces.agent import AgentEvent, SteeringMessage
from specifications.interfaces.harness import (
    HARNESS_PROVIDERS,
    HARNESS_TITLES,
    HarnessFile,
    HarnessHostProtocol,
    HarnessLaunch,
    HarnessQuota,
    HarnessSpec,
    HarnessUnavailableError,
)
from specifications.interfaces.llm import UsageEvent, UsageSinkProtocol, current_model_scope
from specifications.interfaces.sandbox import ExecResult, ProcessChannel, SandboxDriverProtocol

logger = logging.getLogger(__name__)

ADAPTERS: dict[str, type[CliAdapter]] = {"claude_code": ClaudeCodeAdapter, "codex": CodexAdapter}
READY_TIMEOUT_SECONDS = 60.0
# After the CLI ends a turn, its answers to our control requests (context usage) may follow.
SETTLE_SECONDS = 2.0
INTERRUPT_GRACE_SECONDS = 10.0
SOCKET_DIR = "/tmp/majordome-harness"
# Platform tools that act on the session's cloud sandbox: off when the CLI runs on a runner.
SANDBOX_BOUND_TOOLS = frozenset(
    {
        "clone_repository",
        "set_active_repository",
        "git_push",
        "git_open_pr",
        "process_start",
        "process_list",
        "process_output",
        "process_stop",
        "process_wait",
    }
)
RUNNER_NOTE = (
    "You run on the person's own machine (their runner), not in a cloud sandbox: clone and "
    "publish with git as usual there; the majordome clone_repository, git_push and git_open_pr "
    "tools are not available."
)

ToolRunner = Callable[[str, str, dict[str, Any]], Awaitable[str]]


class SandboxHost:
    """The session's own sandbox, through the turn's driver."""

    name = "sandbox"

    def __init__(
        self,
        driver: SandboxDriverProtocol,
        ensure: Callable[[str], Awaitable[None]] | None,
        hold_seconds: float,
    ) -> None:
        self._driver = driver
        self._ensure = ensure
        self._hold_seconds = hold_seconds

    async def prepare(self, session_id: str) -> None:
        if self._ensure is not None:
            await self._ensure(session_id)
        self._driver.hold_awake(session_id, self._hold_seconds, reason="harness")

    async def write_file(
        self, session_id: str, path: str, content: str, executable: bool = False
    ) -> None:
        await self._driver.write_file(session_id, path, content, overwrite=True)
        if executable:
            await self._driver.exec_command(
                session_id, f"chmod +x {shlex.quote(path)}", timeout_seconds=20
            )

    async def open(
        self, session_id: str, argv: list[str], env: dict[str, str], workdir: str
    ) -> ProcessChannel:
        return await self._driver.open_process(session_id, argv, env, workdir)


@dataclass
class _Process:
    """A supervisor and its CLI, possibly kept warm between turns."""

    channel: SupervisorChannel
    adapter: CliAdapter
    host: HarnessHostProtocol
    digest: str
    kind: str
    bridges: dict[int, McpBridge] = field(default_factory=dict)
    thread_id: str | None = None
    idle: asyncio.TimerHandle | None = None
    alive: bool = True


class HarnessEngine:
    """Every harness turn of this process, and the warm CLIs between them."""

    def __init__(
        self,
        registry: ToolRegistry,
        run_tool: ToolRunner,
        *,
        idle_seconds: float = 600.0,
    ) -> None:
        self.registry = registry
        self.run_tool = run_tool
        self.idle_seconds = idle_seconds
        self.usage_sink: UsageSinkProtocol | None = None
        self._processes: dict[str, _Process] = {}
        self._runs: dict[str, _Run] = {}
        self._closing: set[asyncio.Future[None]] = set()

    # -- control from the orchestrator ------------------------------------------------------

    def is_running(self, session_id: str) -> bool:
        return session_id in self._runs

    def steer(self, session_id: str, message: SteeringMessage) -> bool:
        run = self._runs.get(session_id)
        return run.steer(message) if run is not None else False

    def withdraw_steering(self, session_id: str, message_id: str) -> None:
        run = self._runs.get(session_id)
        if run is not None:
            run.withdraw(message_id)

    async def close_session(self, session_id: str) -> None:
        """Stop the session's warm CLI (the session ended, was released or changed host)."""
        process = self._processes.pop(session_id, None)
        if process is not None:
            await _close(process)

    async def shutdown(self) -> None:
        for session_id in list(self._processes):
            await self.close_session(session_id)

    # -- one turn -------------------------------------------------------------------------

    async def run_turn(
        self,
        *,
        spec: HarnessSpec,
        prompt: str,
        exec_ctx: ExecutionContext,
        synthetic: bool = False,
    ) -> TurnEnd:
        """Run one turn; the events go to the turn's queue. Never raises for a harness failure:
        the turn ends with an ``error`` status carrying its ``error_kind``."""
        run = _Run(self, spec, exec_ctx)
        self._runs[exec_ctx.session_id] = run
        try:
            return await run.execute(prompt, synthetic)
        finally:
            self._runs.pop(exec_ctx.session_id, None)
            await run.return_untaken_steering()

    # -- processes --------------------------------------------------------------------------

    def warm_process(
        self, session_id: str, launch: HarnessLaunch, host_name: str
    ) -> _Process | None:
        process = self._processes.get(session_id)
        if process is None:
            return None
        # A channel that ended while idle (its connection dropped) has no CLI behind it.
        usable = process.alive and not process.channel.closed
        if usable and process.digest == launch.digest and process.host.name == host_name:
            if process.idle is not None:
                process.idle.cancel()
                process.idle = None
            return process
        self._processes.pop(session_id, None)
        self._background(_close(process))
        return None

    def _background(self, coro: Awaitable[None]) -> None:
        task = asyncio.ensure_future(coro)
        self._closing.add(task)
        task.add_done_callback(self._closing.discard)

    def keep_warm(self, session_id: str, process: _Process) -> None:
        self._processes[session_id] = process
        loop = asyncio.get_running_loop()
        process.idle = loop.call_later(
            self.idle_seconds, lambda: self._background(self._expire(session_id, process))
        )

    async def _expire(self, session_id: str, process: _Process) -> None:
        if self._processes.get(session_id) is process and session_id not in self._runs:
            self._processes.pop(session_id, None)
            await _close(process)


async def _close(process: _Process) -> None:
    process.alive = False
    if process.idle is not None:
        process.idle.cancel()
    with contextlib.suppress(Exception):
        await process.channel.close()


class _Run:
    """One harness turn: the engine's ``HarnessSink`` for the adapter."""

    def __init__(
        self, engine: HarnessEngine, spec: HarnessSpec, exec_ctx: ExecutionContext
    ) -> None:
        self.engine = engine
        self.spec = spec
        self.ctx = exec_ctx
        self.session_id = exec_ctx.session_id
        self.launch: HarnessLaunch | None = None
        self.process: _Process | None = None
        self.violation: str | None = None
        self.waiting = False
        self._steering: list[SteeringMessage] = []
        self._delivering = asyncio.Lock()
        self._live = False
        self._tasks: set[asyncio.Task[None]] = set()
        self._title = HARNESS_TITLES.get(spec.kind, spec.kind)

    # -- HarnessSink ------------------------------------------------------------------------

    async def emit(self, event_type: str, payload: dict[str, Any]) -> None:
        await self.ctx.event_queue.put(
            AgentEvent(event_type=event_type, session_id=self.session_id, payload=payload)
        )

    async def send(self, line: str) -> None:
        if self.process is not None:
            await self.process.channel.send({"t": "stdin", "data": line})

    async def gate(self, call: PlatformCall) -> str | None:
        return await self.engine.registry.gate_call(call.name, call.arguments)

    async def model_seen(self, model: str) -> None:
        launch = self.launch
        if launch is None or not launch.allowed_models or self.violation:
            return
        if model in launch.allowed_models or model == launch.model:
            return
        self.violation = model
        logger.warning("Harness model %s is not allowed in session %s", model, self.session_id)
        if self.process is not None:
            await self.process.adapter.interrupt()

    async def usage(self, step: StepUsage) -> None:
        launch = self.launch
        credential = launch.credential if launch is not None else None
        provider = HARNESS_PROVIDERS.get(self.spec.kind, "")
        model_id = f"{provider}/{step.model}" if provider and "/" not in step.model else step.model
        list_cost = (
            step.list_cost_usd
            if step.list_cost_usd is not None
            else estimate_cost_usd(
                model_id,
                step.prompt_tokens,
                step.output_tokens,
                step.cache_read_tokens,
                step.cache_creation_tokens,
            )
        )
        # A subscription pays nothing per call; its value is shown, never counted as spend.
        paid = credential is not None and credential.kind == "api_key"
        cost = list_cost if paid else 0.0
        if paid:
            self.ctx.turn_spend.parent_usd += cost
        self.ctx.measured_prompt_tokens = step.prompt_tokens
        await self.emit(
            "model_usage",
            {
                "model": model_id,
                "role": "harness",
                "prompt_tokens": step.prompt_tokens,
                "completion_tokens": step.output_tokens,
                "cache_read_tokens": step.cache_read_tokens,
                "cache_creation_tokens": step.cache_creation_tokens,
                "cost_usd": cost,
                "list_cost_usd": list_cost,
                "context_tokens": step.prompt_tokens,
                "context_window": step.context_window,
                "finish_reason": "harness",
            },
        )
        await self._record_usage(model_id, step, cost, credential)

    async def _record_usage(
        self, model_id: str, step: StepUsage, cost: float, credential: Any
    ) -> None:
        sink = self.engine.usage_sink
        scope = current_model_scope.get()
        if sink is None or scope is None:
            return
        try:
            await sink.record(
                UsageEvent(
                    org_id=scope.org_id,
                    user_id=scope.user_id,
                    model=model_id,
                    prompt_tokens=step.prompt_tokens,
                    completion_tokens=step.output_tokens,
                    cost_usd=cost,
                    session_id=scope.session_id,
                    cache_read_tokens=step.cache_read_tokens,
                    cache_creation_tokens=step.cache_creation_tokens,
                    key_source=str(getattr(credential, "key_source", "user") or "user"),
                    agent_id=scope.agent_id,
                    credential_id=getattr(credential, "credential_id", None),
                    turn_id=scope.turn_id,
                    call_role="harness",
                    requester_user_id=scope.requester_user_id,
                )
            )
        except Exception as err:  # the ledger must never fail the turn
            logger.warning("Harness usage not recorded: %s", err)

    async def quota(self, quota: HarnessQuota) -> None:
        launch = self.launch
        store = self.ctx.callbacks.harness_quota
        credential = launch.credential if launch is not None else None
        if store is not None:
            with contextlib.suppress(Exception):
                await store(credential.credential_id if credential else None, quota)
        await self.emit("harness_quota", dict(quota))

    async def _record_credential_health(self, end: TurnEnd) -> None:
        """Tell the platform whether the provider accepted the credential that paid: a refusal
        alone fails a turn without anyone seeing why, and a scheduled run has no one watching."""
        credential = self.launch.credential if self.launch is not None else None
        record = self.ctx.callbacks.harness_credential_health
        if credential is None or not credential.credential_id or record is None:
            return
        if end.error_kind == "harness_auth":
            refusal: str | None = end.error or "refused"
        elif end.error is None and not end.interrupted:
            refusal = None
        else:
            return
        with contextlib.suppress(Exception):
            await record(credential.credential_id, refusal)

    async def thread(self, thread_id: str) -> None:
        if self.process is not None:
            if self.process.thread_id == thread_id:
                return
            self.process.thread_id = thread_id
        remember = self.ctx.callbacks.harness_thread
        if remember is not None:
            with contextlib.suppress(Exception):
                await remember(self.spec.kind, thread_id)

    async def file_changed(self, path: str) -> None:
        on_diff = self.ctx.callbacks.diff
        run = self._command_runner()
        if on_diff is None or run is None:
            return
        with contextlib.suppress(Exception):
            diff = await file_diff(run, path)
            if diff is not None:
                on_diff(diff)

    def _command_runner(self) -> RunCommand | None:
        """Where short commands (diffs) run: the host itself when it can (a runner), else the
        session's sandbox through the driver."""
        launch = self.launch
        host = launch.host if launch is not None else None
        exec_on_host = getattr(host, "exec", None)
        if exec_on_host is not None:

            async def on_host(command: str, workdir: str, seconds: int) -> ExecResult:
                return cast(
                    ExecResult, await exec_on_host(self.session_id, command, workdir, seconds)
                )

            return on_host
        driver = self.engine.registry.driver
        if driver is None:
            return None

        async def on_driver(command: str, workdir: str, seconds: int) -> ExecResult:
            return await driver.exec_command(
                self.session_id, command, workdir=workdir, timeout_seconds=seconds
            )

        return on_driver

    # -- steering ---------------------------------------------------------------------------

    def steer(self, message: SteeringMessage) -> bool:
        if not self._live or self.process is None or not self.process.adapter.supports_steering:
            return False
        sole = self.launch.sole_author if self.launch is not None else ""
        if sole and message.author_user_id != sole:
            return False  # it stays stored, and runs as a turn of its author's own
        self._steering.append(message)
        task = asyncio.ensure_future(self._deliver_steering())
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return True

    def withdraw(self, message_id: str) -> None:
        self._steering = [m for m in self._steering if m.message_id != message_id]

    async def _deliver_steering(self) -> None:
        async with self._delivering:
            while self._steering and self._live and self.process is not None:
                message, before = self._steering[0], self.ctx.turn
                await self._checkpoint_before_message()
                # The turn may have ended, or the message been withdrawn, during the snapshot.
                if not self._live or message not in self._steering:
                    self.ctx.turn = before
                    continue
                self._steering.remove(message)
                if not await self.process.adapter.steer(message.content):
                    self.ctx.turn = before
                    self._steering.insert(0, message)
                    return
                await self.emit(
                    "user_steer",
                    {
                        "content": message.content,
                        "message_id": message.message_id,
                        "author_user_id": message.author_user_id,
                    },
                )

    async def _checkpoint_before_message(self) -> None:
        """The CLI may act on a message as soon as it has it, so the snapshot comes first."""
        self.ctx.message_taken()
        if self.process is not None and self.process.host.name == "sandbox":
            # Steering is delivered from a task of its own, outside the turn's context.
            current_execution_ctx.set(self.ctx)
            await self.engine.registry.checkpoint_turn()

    async def return_untaken_steering(self) -> None:
        self._live = False
        if self._steering:
            untaken, self._steering = self._steering, []
            await self.emit(
                "steering_untaken",
                {
                    "messages": [
                        {
                            "content": m.content,
                            "message_id": m.message_id,
                            "author_user_id": m.author_user_id,
                        }
                        for m in untaken
                    ]
                },
            )

    # -- the turn ---------------------------------------------------------------------------

    async def status(self, message: str, **extra: Any) -> None:
        await self.emit(
            "status",
            {
                "state": "running",
                "status": "running",
                "message": message,
                "runtime": self.spec.kind,
                **extra,
            },
        )

    async def execute(self, prompt: str, synthetic: bool) -> TurnEnd:
        try:
            end = await self._execute(prompt, synthetic)
        except HarnessUnavailableError as err:
            end = TurnEnd(error=str(err), error_kind=err.error_kind, resets_at=err.resets_at)
        except asyncio.CancelledError:
            await self._interrupt_quietly()
            raise
        except Exception as err:
            logger.exception("Harness turn failed in %s", self.session_id)
            end = TurnEnd(error=f"{self._title} failed: {err}", error_kind="harness_unavailable")
        await self._finish(end)
        return end

    async def _execute(self, prompt: str, synthetic: bool) -> TurnEnd:
        resolve = self.ctx.callbacks.harness_launch
        if resolve is None:
            raise HarnessUnavailableError(
                "harness_unavailable", f"{self._title} is not set up on this platform."
            )
        await self.status(f"Preparing {self._title}…")
        launch = await resolve(self.spec, prompt)
        self.launch = launch
        host = launch.host or self._sandbox_host()
        await self.status(
            "Starting the sandbox…" if host.name == "sandbox" else "Reaching your runner…"
        )
        await host.prepare(self.session_id)
        if host.name == "sandbox":
            # The repositories live in the sandbox the registry's tools reach (a runner's are on
            # the member's machine, out of their reach).
            await self.engine.registry.checkpoint_turn()
        message = compose_message(prompt, launch, synthetic=synthetic, host=host.name)
        process = await self._begin(launch, host, message)
        # Only now: a message steered in before the person's own would reach the CLI first.
        self._live = True
        await self.status("Thinking…")
        end = await self._pump(process)
        await self._settle(process)
        if process.alive and end.error_kind not in ("harness_auth", "harness_unavailable"):
            self.engine.keep_warm(self.session_id, process)
        else:
            self.engine._processes.pop(self.session_id, None)
            await _close(process)
        return end

    def _sandbox_host(self) -> SandboxHost:
        driver = self.engine.registry.driver
        if driver is None:
            raise HarnessUnavailableError(
                "harness_unavailable", "This platform has no sandbox driver."
            )
        return SandboxHost(
            driver, self.ctx.callbacks.ensure_sandbox, self.engine.idle_seconds + 120
        )

    async def _begin(
        self, launch: HarnessLaunch, host: HarnessHostProtocol, message: str
    ) -> _Process:
        """Send the turn's message to the warm CLI, or to a new one (it resumes the thread)."""
        process = self.engine.warm_process(self.session_id, launch, host.name)
        if process is not None:
            process.adapter.rebind(launch, self)
            self.process = process
            try:
                await process.adapter.start_turn(message)
                return process
            except (ConnectionError, OSError) as err:
                # The connection died between the liveness check and this write.
                logger.info("The warm %s was gone (%s); starting a new one", self._title, err)
                self.engine._processes.pop(self.session_id, None)
                await _close(process)
        process = await self._start(launch, host)
        self.process = process
        await process.adapter.start_turn(message)
        return process

    async def _start(self, launch: HarnessLaunch, host: HarnessHostProtocol) -> _Process:
        adapter_type = ADAPTERS.get(self.spec.kind)
        if adapter_type is None:
            raise HarnessUnavailableError(
                "harness_unavailable", f"Unknown harness '{self.spec.kind}'."
            )
        adapter = adapter_type(launch, self)
        adapter.permission_mode = self.ctx.policy.permission_mode
        socket = f"{SOCKET_DIR}/{uuid.uuid4().hex[:12]}.sock"
        supervisor = f"{launch.tools_dir}/bin/majordome-harness"
        mcp_command = [supervisor, "mcp", "--socket", socket]
        files = [
            *adapter.config_files(mcp_command),
            *(HarnessFile(adapter.place(f.path), f.content, f.executable) for f in launch.files),
        ]
        for item in files:
            await host.write_file(self.session_id, item.path, item.content, item.executable)
        await self.status(f"Starting {self._title}…")
        channel = SupervisorChannel(
            await host.open(self.session_id, [supervisor, "serve"], {}, launch.workdir)
        )
        process = _Process(
            channel, adapter, host, launch.digest, self.spec.kind, thread_id=launch.thread_id
        )
        self.process = process
        await self._await_ready(channel)
        secret_env = adapter.secret_fd_env()
        if secret_env and launch.credential is not None:
            await channel.send({"t": "secret", "value": launch.credential.secret})
        await channel.send(
            {
                "t": "start",
                "argv": adapter.argv(mcp_command),
                "env": adapter.env(),
                "secret_fd_env": secret_env or "",
                "mcp_socket": socket,
                **({} if launch.mcp_peer_check else {"mcp_any_peer": True}),
            }
        )
        await adapter.begin()
        return process

    async def _await_ready(self, channel: SupervisorChannel) -> None:
        deadline = time.monotonic() + READY_TIMEOUT_SECONDS
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise HarnessUnavailableError(
                    "harness_unavailable", f"{self._title}'s supervisor did not start."
                )
            frame = await asyncio.wait_for(channel.next_frame(), remaining)
            if frame.get("t") == "ready":
                return
            if frame.get("t") in ("closed", "exit"):
                detail = channel.stderr_tail.strip()[-600:]
                raise HarnessUnavailableError(
                    "harness_unavailable",
                    f"{self._title} could not start in this sandbox (is the harness tools image "
                    f"mounted?). {detail}".strip(),
                )

    async def _pump(self, process: _Process) -> TurnEnd:
        """Handle the CLI's frames until it ends the turn."""
        while True:
            frame = await process.channel.next_frame()
            kind = frame.get("t")
            if kind == "cli":
                end = await process.adapter.on_line(str(frame.get("data") or ""))
                if end is not None:
                    return self._judged(end)
            elif kind == "mcp_open":
                excluded = SANDBOX_BOUND_TOOLS if process.host.name != "sandbox" else frozenset()
                process.bridges[int(frame.get("conn") or 0)] = McpBridge(
                    self.engine.registry, self.engine.run_tool, self.gate, excluded
                )
            elif kind == "mcp":
                self._serve_mcp(process, int(frame.get("conn") or 0), str(frame.get("data") or ""))
            elif kind == "mcp_close":
                process.bridges.pop(int(frame.get("conn") or 0), None)
            elif kind == "error":
                logger.info("Harness supervisor: %s", frame.get("message"))
            elif kind in ("exit", "closed"):
                process.alive = False
                detail = process.channel.stderr_tail.strip()[-1200:]
                return self._judged(
                    TurnEnd(
                        error=f"{self._title} stopped unexpectedly (exit {frame.get('code', '?')}). {detail}".strip(),
                        error_kind="harness_unavailable",
                    )
                )

    async def _end_if_waiting(self, process: _Process) -> None:
        """A wait registered by the call just answered ends the turn, as in the native loop:
        the CLI is interrupted once it has the tool's result, and the wake turn resumes it."""
        if self.waiting or not self.ctx.wait_registered:
            return
        self.ctx.wait_registered = False
        self.waiting = True
        with contextlib.suppress(Exception):
            await process.adapter.interrupt()

    def _judged(self, end: TurnEnd) -> TurnEnd:
        if self.waiting and end.error is None:
            return TurnEnd(answer=end.answer, waiting=True)
        if self.violation:
            return TurnEnd(
                error=(
                    f"{self._title} used the model '{self.violation}', which this organization "
                    "does not allow; the turn was stopped."
                ),
                error_kind="model_not_allowed",
            )
        return end

    def _serve_mcp(self, process: _Process, conn: int, data: str) -> None:
        bridge = process.bridges.get(conn)
        if bridge is None:
            return

        async def answer() -> None:
            reply = await bridge.handle(data)
            if reply is not None:
                await process.channel.send({"t": "mcp", "conn": conn, "data": reply})
            await self._end_if_waiting(process)

        # In the turn's own task context: the call sees this turn's gates and callbacks.
        task = asyncio.ensure_future(answer())
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _settle(self, process: _Process) -> None:
        """Let late answers to control requests (context usage) arrive before the next turn."""
        if not process.alive:
            return
        with contextlib.suppress(Exception):
            await process.adapter.request_context_usage()
        deadline = time.monotonic() + SETTLE_SECONDS
        while process.adapter.awaiting_controls and process.alive:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            try:
                frame = await asyncio.wait_for(process.channel.next_frame(), remaining)
            except TimeoutError:
                break
            if frame.get("t") == "cli":
                await process.adapter.on_line(str(frame.get("data") or ""))
            elif frame.get("t") in ("exit", "closed"):
                process.alive = False
        process.adapter.awaiting_controls.clear()

    async def _interrupt_quietly(self) -> None:
        """The person stopped the turn: interrupt the CLI and let it end, keeping the process."""
        self._live = False
        process = self.process
        if process is None or not process.alive:
            return

        async def wind_down() -> None:
            await process.adapter.interrupt()
            deadline = time.monotonic() + INTERRUPT_GRACE_SECONDS
            while time.monotonic() < deadline:
                frame = await asyncio.wait_for(
                    process.channel.next_frame(), deadline - time.monotonic()
                )
                if frame.get("t") == "cli" and await process.adapter.on_line(
                    str(frame.get("data") or "")
                ):
                    self.engine.keep_warm(self.session_id, process)
                    return
                if frame.get("t") in ("exit", "closed"):
                    break
            self.engine._processes.pop(self.session_id, None)
            await _close(process)

        with contextlib.suppress(Exception):
            await asyncio.shield(wind_down())

    async def _finish(self, end: TurnEnd) -> None:
        self._live = False
        for task in list(self._tasks):
            task.cancel()
        await self._record_credential_health(end)
        if end.error is not None:
            payload: dict[str, Any] = {
                "state": "error",
                "status": "error",
                "message": end.error,
                "error": end.error,
                "runtime": self.spec.kind,
            }
            if end.error_kind:
                payload["error_kind"] = end.error_kind
            if end.resets_at:
                payload["resets_at"] = end.resets_at
            await self.emit("status", payload)
            return
        if end.waiting:
            await self.emit(
                "status",
                {
                    "state": "waiting",
                    "status": "waiting",
                    "message": "Turn entered waiting state for external condition.",
                    "runtime": self.spec.kind,
                },
            )
            return
        await self.emit("answer", {"content": end.answer})
        await self.emit(
            "status",
            {
                "state": "completed",
                "status": "completed",
                "message": "Turn complete.",
                "runtime": self.spec.kind,
            },
        )


def compose_message(
    prompt: str, launch: HarnessLaunch, *, synthetic: bool, host: str = "sandbox"
) -> str:
    """The person's message with the turn's context in front of it.

    The CLI freezes its system prompt after the first request, so everything that changes per
    turn (memories, repository instructions, GitHub activity) travels here instead.
    """
    parts: list[str] = []
    if launch.seed_transcript:
        parts.append(
            "<system-reminder>\nMessages of this conversation you have not seen yet (from "
            "before you joined it, or answered by another agent), oldest first:\n"
            + launch.seed_transcript
            + "\n</system-reminder>"
        )
    notes = [launch.context_note] if launch.context_note else []
    if host != "sandbox":
        notes.append(RUNNER_NOTE)
    if notes:
        parts.append("<system-reminder>\n" + "\n\n".join(notes) + "\n</system-reminder>")
    body = (automatic_turn_prompt(prompt).content or prompt) if synthetic else prompt
    parts.append(body)
    return "\n\n".join(parts)
