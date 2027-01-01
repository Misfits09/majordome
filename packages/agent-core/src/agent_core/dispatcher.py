"""
Tool Dispatcher: runs a step's tool calls in order (``call_order``), reads beside each other,
and serialises edits of one file.
"""

from __future__ import annotations

import asyncio
import json
import math
import os
import threading
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import AsyncExitStack, asynccontextmanager
from typing import Any

from opentelemetry import trace
from opentelemetry.trace import Status, StatusCode

from agent_core.argument_redaction import redact_arguments
from agent_core.call_order import run_in_order
from agent_core.context import current_execution_ctx
from agent_core.repeats import repeat_note
from agent_core.skill_blocks import is_skill_text
from agent_core.subagent_scope import CHILD_RUNNING_TOOLS, current_tool_call_id
from agent_core.tool_slot import ToolSlot, current_tool_slot
from agent_core.tools.clamp import WINDOWED_TOOLS, capturing_cuts
from agent_core.tools.live_output import LiveOutput, current_live_output
from agent_core.tools.offload import (
    DEFAULT_OFFLOAD_THRESHOLD,
    is_delegation_report,
    offload_tool_output,
    result_limit,
)
from agent_core.tools.patch_files import edited_paths
from agent_core.tools.registry import ToolRegistry
from agent_core.transcript import INTERRUPTED_TOOL_RESULT
from specifications.interfaces.agent import AgentEvent
from specifications.interfaces.llm import ChatMessage

_tracer = trace.get_tracer("agent_core.dispatcher")

# A turn may fan out several tools at once (parallel reads, subagent delegations). The fan-out
# of one session, the tools running in the whole process and each tool's working time are all
# bounded, so one session cannot starve the others, exhaust the pod or hang a turn forever. The
# timeout is deliberately generous (matches the sandbox lifetime) because a legitimate
# install/build can run for minutes. Time spent waiting for a person is not working time.
_DEFAULT_MAX_CONCURRENCY = 8
_DEFAULT_PROCESS_CONCURRENCY = 64
_DEFAULT_TOOL_TIMEOUT_SECONDS = 600
# How often the watchdog looks at a call that is waiting for a person.
_WATCH_INTERVAL_SECONDS = 1.0


def _env_positive_int(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw and raw.strip().isdigit() and int(raw) > 0:
        return int(raw)
    return default


def _parse_arguments(raw_args: Any) -> tuple[dict[str, Any], str | None]:
    """Decode model-supplied tool arguments without ever raising."""
    if isinstance(raw_args, dict):
        return raw_args, None
    if not raw_args:
        return {}, None
    try:
        parsed = json.loads(raw_args)
    except (TypeError, ValueError) as err:
        return {}, f"arguments are not valid JSON ({err})"
    if not isinstance(parsed, dict):
        return {}, "arguments must be a JSON object"
    return parsed, None


# Edits of one file are serialised: concurrent read-modify-write would lose one of them.
# How long a stopped call gets to end what it started (see ``sandbox_driver.command_kill``).
_STOPPING_SECONDS = 20.0
_PATH_LOCKED_TOOLS = frozenset({"file_write", "file_edit", "apply_patch"})


class ToolDispatcher:
    """Dispatches tool executions, reads in parallel, with a lock per edited file."""

    def __init__(
        self,
        registry: ToolRegistry,
        *,
        max_concurrency: int | None = None,
        tool_timeout_seconds: int | None = None,
        process_concurrency: int | None = None,
        redactor: Callable[[str], tuple[str, int] | str] | None = None,
    ) -> None:
        self.registry = registry
        self.redactor = redactor
        # (session_id, path) -> [lock, holders]. Scoped per session so two sessions editing
        # a same-named file do not serialize each other, and entries are dropped as soon
        # as nobody holds or awaits them, which keeps the map from growing for ever.
        self._file_locks: dict[tuple[str, str], list[Any]] = {}
        # Per session: how many of one session's calls run at once.
        self.max_concurrency = max_concurrency or _env_positive_int(
            "MAJORDOME_TOOL_MAX_CONCURRENCY", _DEFAULT_MAX_CONCURRENCY
        )
        self.process_concurrency = process_concurrency or _env_positive_int(
            "MAJORDOME_TOOL_PROCESS_CONCURRENCY", _DEFAULT_PROCESS_CONCURRENCY
        )
        self.tool_timeout_seconds = tool_timeout_seconds or _env_positive_int(
            "MAJORDOME_TOOL_TIMEOUT_SECONDS", _DEFAULT_TOOL_TIMEOUT_SECONDS
        )
        self._process_limit = asyncio.Semaphore(self.process_concurrency)
        # (session_id, delegating) -> [semaphore, users]; dropped when no call of the session
        # holds or awaits it. Delegations are counted apart from the tools their children run.
        self._session_limits: dict[tuple[str, bool], list[Any]] = {}

    @asynccontextmanager
    async def file_lock(self, session_id: str, file_path: str) -> AsyncIterator[None]:
        key = (session_id, file_path)
        entry = self._file_locks.get(key)
        if entry is None:
            entry = [asyncio.Lock(), 0]
            self._file_locks[key] = entry
        entry[1] += 1
        try:
            async with entry[0]:
                yield
        finally:
            entry[1] -= 1
            if entry[1] == 0:
                self._file_locks.pop(key, None)

    @asynccontextmanager
    async def _slot(self, session_id: str, name: str) -> AsyncIterator[ToolSlot]:
        """A slot under the limits of ``name``, released on exit: the session's and the process's
        with the tool budget, or for a delegation the session's limit of delegations alone."""
        delegating = name in CHILD_RUNNING_TOOLS
        key = (session_id, delegating)
        entry = self._session_limits.get(key)
        if entry is None:
            entry = [asyncio.Semaphore(self.max_concurrency), 0]
            self._session_limits[key] = entry
        entry[1] += 1
        limits = [entry[0]] if delegating else [entry[0], self._process_limit]
        slot = ToolSlot(limits, math.inf if delegating else self.tool_timeout_seconds)
        try:
            await slot.acquire()
            yield slot
        finally:
            slot.release()
            entry[1] -= 1
            if entry[1] == 0:
                self._session_limits.pop(key, None)

    async def _within_budget(self, slot: ToolSlot, name: str, args: dict[str, Any]) -> str:
        """Run the tool, failing it once its working time (waits for a person excluded) is spent."""
        token = current_tool_slot.set(slot)
        try:
            task = asyncio.ensure_future(self.registry.call_tool(name, args))
        finally:
            current_tool_slot.reset(token)
        try:
            while True:
                remaining = slot.remaining()
                if remaining <= 0 and not slot.waiting:
                    task.cancel()
                    await asyncio.wait({task})
                    raise TimeoutError(round(slot.budget_seconds))
                timeout = _WATCH_INTERVAL_SECONDS if slot.waiting else remaining
                done, _ = await asyncio.wait({task}, timeout=min(timeout, _WATCH_INTERVAL_SECONDS))
                if done:
                    return task.result()
        except asyncio.CancelledError:
            task.cancel()
            # Stop is not done while the tool still ends its command in the sandbox.
            await asyncio.wait({task}, timeout=_STOPPING_SECONDS)
            raise

    async def _run_tool(self, session_id: str, name: str, args: dict[str, Any]) -> str:
        async with self._slot(session_id, name) as slot:
            return await self._within_budget(slot, name, args)

    async def run_guarded(self, session_id: str, name: str, args: dict[str, Any]) -> str:
        """Run one tool under the session's limits, its time budget and, for an edit, the
        file's lock. Raises ``TimeoutError`` when the budget is spent."""
        named = edited_paths(name, args) if name in _PATH_LOCKED_TOOLS else []
        # The files, not their spelling (``a.py`` and ``/workspace/a.py`` are one file), taken in
        # one order so two patches of the same files cannot wait on each other.
        files = sorted({self.registry.workspace_file(path) for path in named})
        async with AsyncExitStack() as locks:
            for file_path in files:
                await locks.enter_async_context(self.file_lock(session_id, file_path))
            return await self._run_tool(session_id, name, args)

    @staticmethod
    def _live_output(
        call_id: str,
        event_queue: asyncio.Queue[AgentEvent | None],
        redactor: Callable[[str], Any] | None,
    ) -> LiveOutput:
        """The sink a tool call streams its command output to, as ``command_output`` events.

        Drivers may call it from a worker thread, so events from other threads are handed to the
        loop; from the loop's own thread they are queued at once, which keeps them ahead of the
        call's ``tool_completed``.
        """
        loop = asyncio.get_running_loop()
        loop_thread = threading.get_ident()
        session_id = (ctx.session_id if (ctx := current_execution_ctx.get()) else "") or ""

        def emit(text: str) -> None:
            event = AgentEvent(
                event_type="command_output",
                session_id=session_id,
                payload={"tool_call_id": call_id, "text": text},
            )
            if threading.get_ident() == loop_thread:
                event_queue.put_nowait(event)
            else:
                loop.call_soon_threadsafe(event_queue.put_nowait, event)

        def redact(text: str) -> str:
            if redactor is None:
                return text
            result = redactor(text)
            return result[0] if isinstance(result, tuple) else str(result)

        return LiveOutput(emit, redact)

    def _redacted(self, output: str, full: str | None) -> tuple[str, str | None, int]:
        """The result and its uncut text as the organization lets them be shown and kept."""
        ctx = current_execution_ctx.get()
        redactor = self.redactor or (
            ctx.callbacks.redact_tool_output if ctx and ctx.callbacks else None
        )
        if redactor is None or not isinstance(output, str):
            return output, full, 0

        def scrub(text: str) -> tuple[str, int]:
            result = redactor(text)
            return result if isinstance(result, tuple) else (str(result), 0)

        shown, count = scrub(output)
        return shown, None if full is None else scrub(full)[0], count

    async def execute_single_tool(
        self,
        session_id: str,
        tc: dict[str, Any],
        event_queue: asyncio.Queue[AgentEvent | None],
    ) -> tuple[str, str, str, int]:
        call_id = tc.get("id") or str(uuid.uuid4().hex[:8])
        tool_name = tc.get("name") or "unknown"
        raw_args = tc.get("arguments") or "{}"

        ctx = current_execution_ctx.get()
        redactor = self.redactor or (
            ctx.callbacks.redact_tool_output if ctx and ctx.callbacks else None
        )
        # Every event carries these: the call itself runs from ``raw_args``, never from one.
        redacted_args = redact_arguments(raw_args, redactor)

        await event_queue.put(
            AgentEvent(
                event_type="tool_call",
                session_id=session_id,
                payload={"id": call_id, "name": tool_name, "arguments": redacted_args},
            )
        )

        start_time = time.monotonic()
        args, argument_error = _parse_arguments(raw_args)
        live = self._live_output(call_id, event_queue, redactor)

        timeout_seconds = self.tool_timeout_seconds
        timed_out = False
        # Tool arguments are deliberately not span attributes: they can carry secrets.
        live_token = current_live_output.set(live)
        call_token = current_tool_call_id.set(call_id)
        with _tracer.start_as_current_span(
            "agent.tool",
            attributes={"majordome.tool": tool_name, "majordome.session_id": session_id},
        ) as span:
            try:
                if argument_error is not None:
                    hint = self.registry.argument_hint(tool_name)
                    raise ValueError(
                        f"{argument_error}. Send the call again as one complete JSON object with "
                        f"nothing else, and only this tool's own arguments. {hint}".strip()
                    )
                with capturing_cuts() as cuts:
                    output = await self.run_guarded(session_id, tool_name, args)
                status = "completed"
            except TimeoutError as err:
                if err.args and isinstance(err.args[0], int):
                    timeout_seconds = err.args[0]  # a command's deadline had raised the budget
                # Distinguish an over-budget tool from a failed one: the trace records both the
                # status and the limit so a hung tool is attributable rather than a generic error.
                output = f"Tool execution timed out after {timeout_seconds}s"
                status = "timeout"
                timed_out = True
                span.set_status(Status(StatusCode.ERROR, status))
            except Exception as err:
                output = f"Tool execution failed: {err}"
                status = "error"
                span.record_exception(err)
                span.set_status(Status(StatusCode.ERROR, str(err)))
            span.set_attribute("majordome.tool_status", status)
            current_tool_call_id.reset(call_token)
            current_live_output.reset(live_token)
            live.close()

        duration_ms = max(1, int((time.monotonic() - start_time) * 1000))
        full = cuts.restore(output) if status == "completed" and isinstance(output, str) else None

        output, full, redacted_count = self._redacted(output, full)

        # A skill's instructions are never offloaded: the agent must follow all of them, and
        # they are already bounded (``standing.MAX_SKILL_CHARS``) and exempt from pruning. A
        # remainder counts as instructions: it is as long as the block it completes, and cutting
        # it would drop exactly what the agent asked for by loading the skill again.
        if (
            isinstance(output, str)
            and tool_name not in WINDOWED_TOOLS
            and not is_skill_text(tool_name, output)
            and not (status == "completed" and is_delegation_report(tool_name, args))
        ):
            driver = getattr(self.registry, "driver", None)
            threshold = (
                ctx.policy.output_offload_threshold
                if ctx and hasattr(ctx.policy, "output_offload_threshold")
                else DEFAULT_OFFLOAD_THRESHOLD
            )
            output = await offload_tool_output(
                output,
                session_id=session_id,
                call_id=call_id,
                threshold=result_limit(tool_name, args, threshold),
                driver=driver,
                session_files=ctx.callbacks.session_files if ctx and ctx.callbacks else None,
                tool_name=tool_name,
                full=full,
            )

        payload: dict[str, Any] = {
            "id": call_id,
            "name": tool_name,
            "arguments": redacted_args,
            "result": output,
            "status": status,
            "duration_ms": duration_ms,
            "timed_out": timed_out,
            "timeout_ms": timeout_seconds * 1000,
        }
        if redacted_count:
            payload["redacted"] = redacted_count
        if live.workdir:
            payload["cwd"] = live.workdir

        await event_queue.put(
            AgentEvent(
                event_type="tool_completed",
                session_id=session_id,
                payload=payload,
            )
        )
        return call_id, tool_name, output, duration_ms

    async def execute_tool_calls(
        self,
        session_id: str,
        tool_calls_raw: dict[int, dict[str, Any]],
        event_queue: asyncio.Queue[AgentEvent | None],
        messages: list[ChatMessage],
        *,
        text: str = "",
        reasoning: str = "",
        reasoning_blocks: list[dict[str, Any]] | None = None,
        record: Callable[[ChatMessage | None], Awaitable[None]] | None = None,
    ) -> None:
        """Run the calls of one step side by side and add them, answered, to ``messages``.

        ``record`` makes them durable: awaited with ``None`` once the calls are in ``messages``
        and before any runs, then with each result as it arrives.
        """
        ordered = list(tool_calls_raw.values())
        # The assistant message and its results must agree on ids, and providers may omit
        # them, so every call gets a stable id before anything is recorded.
        for tc in ordered:
            tc["id"] = tc.get("id") or f"call_{uuid.uuid4().hex[:12]}"
        messages.append(
            ChatMessage(
                role="assistant",
                # What the model said and thought before calling: some providers require the
                # reasoning back with these calls (see ``llm_gateway.gateway.reasoning_replay``).
                content=text or None,
                reasoning=reasoning or None,
                reasoning_blocks=reasoning_blocks or None,
                tool_calls=[
                    {
                        "id": tc["id"],
                        "type": "function",
                        "function": {"name": tc["name"], "arguments": tc["arguments"]},
                    }
                    for tc in ordered
                ],
            )
        )

        earlier = list(messages)
        results: dict[str, ChatMessage] = {}

        def result_of(tc: dict[str, Any], content: str) -> ChatMessage:
            if note := repeat_note(earlier, tc["name"], tc["arguments"], content):
                content = f"{content}\n\n{note}"
            return ChatMessage(role="tool", content=content, tool_call_id=tc["id"])

        # Each call takes its own slot (bounded per session and per process) and carries its
        # own budget, so a slow tool cannot hold its batch open.
        async def _bounded(tc: dict[str, Any]) -> None:
            call_id, _name, output, _duration = await self.execute_single_tool(
                session_id, tc, event_queue
            )
            results[call_id] = result_of(tc, output)
            if record is not None:
                await record(results[call_id])

        try:
            if record is not None:
                await record(None)
            await run_in_order(self.registry, ordered, _bounded)
        finally:
            # Always close every call, even when the batch is cancelled or crashes: an
            # assistant message with unanswered tool calls would make every later model
            # request for this session fail.
            for tc in ordered:
                messages.append(results.get(tc["id"]) or result_of(tc, INTERRUPTED_TOOL_RESULT))
