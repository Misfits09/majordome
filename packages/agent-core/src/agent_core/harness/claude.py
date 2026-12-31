"""Claude Code (``claude -p``) over stream-json, as a turn's agent loop.

The shapes handled here were observed on Claude Code 2.1.333: ``system/init`` (model, session
id), ``stream_event`` deltas (``--include-partial-messages``), ``assistant`` messages (tool
calls and per-call usage, one event per content block, sharing the message id),
``user`` tool results, ``rate_limit_event`` and ``result``. Control requests (``interrupt``,
``get_context_usage``) travel on the same stdin and are answered by ``control_response``.

With ``--replay-user-messages`` the CLI echoes each message when it takes it into a turn. A
message it gets too late for the running turn starts one of its own, after that turn's
``result``: the platform's turn goes on until the CLI has taken everything it was sent.
"""

from __future__ import annotations

import json
import re
import time
import uuid
from collections.abc import Sequence
from typing import Any

from agent_core.harness.cli_tools import (
    CLAUDE_ASKED_TOOLS,
    CLAUDE_UNAVAILABLE_TOOLS,
    claude_display,
    claude_gate,
)
from agent_core.harness.protocol import (
    MAX_SHOWN_RESULT_CHARS,
    CliAdapter,
    CliImage,
    HarnessSink,
    StepUsage,
    TurnEnd,
)
from agent_core.subagent_events import CHILD_TOOL_COMPLETED, CHILD_TOOL_STARTED
from agent_core.tools.clamp import clamp_output
from specifications.interfaces.harness import (
    HARNESS_APPROVAL_TOOL_FULL,
    HarnessFile,
    HarnessLaunch,
    HarnessQuota,
    QuotaWindow,
)

# The session's permission mode, as Claude Code's own. The modes between plan and bypass ask
# the platform for every decision (``--permission-prompt-tool``), which applies the mode.
_PERMISSION_MODES = {"plan": "plan", "bypass": "bypassPermissions"}
_EDIT_TOOLS = frozenset({"Write", "Edit", "MultiEdit", "NotebookEdit"})
# The CLI has no "none" or "minimal" effort.
_EFFORTS = {"none": "low", "minimal": "low"}
# A platform tool may wait for a person: the CLI must not give up on it first.
_MCP_TOOL_TIMEOUT_MS = 24 * 60 * 60 * 1000
_NO_THREAD = "No conversation found with session ID"
_CREATED_TASK = re.compile(r"Task #(\d+)")
_MAX_ERROR_CHARS = 1000


class ClaudeCodeAdapter(CliAdapter):
    kind = "claude_code"
    supports_steering = True  # verified: a mid-turn user message is taken at the next step
    enforces_budget = True  # --max-budget-usd

    def __init__(self, launch: HarnessLaunch, sink: HarnessSink) -> None:
        super().__init__(launch, sink)
        self._calls: dict[str, tuple[str, dict[str, Any], str | None, float]] = {}
        self._usage_seen: set[str] = set()
        self._streamed_messages: set[str] = set()
        self._streaming_message: str | None = None
        # A streamed message's usage, completed by its message_delta (the only event with its
        # final output tokens: its assistant events go out per block, mid-generation).
        self._streamed_usage: dict[str, tuple[str, dict[str, Any]]] = {}
        self._last_context_tokens = 0
        self._context_window = 0
        # Messages written to the CLI that it has not taken yet: uuid -> steering key ("" for
        # the turn's own message).
        self._unconsumed: dict[str, str] = {}
        self._opening = ""
        self._answers: list[str] = []
        self._interrupting = False
        self._checklist = {str(t.get("id")): dict(t) for t in launch.checklist}

    # -- start -------------------------------------------------------------------------

    @property
    def _dir(self) -> str:
        return f"{self.launch.home}/claude"

    def place(self, relative: str) -> str:
        """Where a launch file (``skills/<name>/...``) goes: skills form the session's plugin."""
        if relative.startswith("skills/"):
            return f"{self._dir}/plugin/{relative}"
        return f"{self._dir}/{relative}"

    def config_files(self, mcp_command: list[str]) -> list[HarnessFile]:
        launch = self.launch
        settings: dict[str, Any] = {"model": launch.model}
        if launch.gate_every_call:
            # ``ask`` rules hold in every mode, so hooks see the calls the CLI allows itself.
            settings["permissions"] = {"ask": list(CLAUDE_ASKED_TOOLS)}
        if launch.allowed_models:
            # Subagents (the Task tool's ``model``) and ``/model`` cannot leave the list. The CLI
            # silently swaps a refused model for its default, so the engine verifies anyway.
            settings["availableModels"] = list(launch.allowed_models)
        mcp = {
            "mcpServers": {
                "majordome": {"type": "stdio", "command": mcp_command[0], "args": mcp_command[1:]}
            }
        }
        plugin = {
            "name": "majordome",
            "version": "1.0.0",
            "description": "Majordome session skills",
        }
        return [
            HarnessFile(f"{self._dir}/settings.json", json.dumps(settings, indent=2)),
            HarnessFile(f"{self._dir}/mcp.json", json.dumps(mcp, indent=2)),
            HarnessFile(f"{self._dir}/persona.md", launch.instructions),
            HarnessFile(f"{self._dir}/plugin/.claude-plugin/plugin.json", json.dumps(plugin)),
        ]

    def argv(self, mcp_command: list[str]) -> list[str]:
        launch = self.launch
        policy_mode = _PERMISSION_MODES.get(self.permission_mode, "default")
        argv = [
            f"{launch.tools_dir}/bin/claude",
            "-p",
            "--input-format",
            "stream-json",
            "--output-format",
            "stream-json",
            "--verbose",
            "--include-partial-messages",
            "--replay-user-messages",
            "--model",
            launch.model,
            "--settings",
            f"{self._dir}/settings.json",
            "--setting-sources",
            "",
            "--strict-mcp-config",
            "--mcp-config",
            f"{self._dir}/mcp.json",
            "--plugin-dir",
            f"{self._dir}/plugin",
            "--append-system-prompt-file",
            f"{self._dir}/persona.md",
            "--permission-prompt-tool",
            HARNESS_APPROVAL_TOOL_FULL,
            "--permission-mode",
            policy_mode,
            "--exclude-dynamic-system-prompt-sections",
        ]
        if launch.thread_id:
            argv += ["--resume", launch.thread_id]
        if effort := launch.spec.reasoning_effort:
            argv += ["--effort", _EFFORTS.get(effort, effort)]
        if launch.max_budget_usd:
            argv += ["--max-budget-usd", f"{launch.max_budget_usd:.2f}"]
        disallowed = sorted({*launch.disallowed_cli_tools, *CLAUDE_UNAVAILABLE_TOOLS})
        return [*argv, "--disallowedTools", ",".join(disallowed)]

    def env(self) -> dict[str, str]:
        small = self.launch.small_model
        chores = (
            {"ANTHROPIC_DEFAULT_HAIKU_MODEL": small, "ANTHROPIC_SMALL_FAST_MODEL": small}
            if small
            else {}
        )
        unread = (
            {"CLAUDE_CODE_DISABLE_CLAUDE_MDS": "1"}
            if self.launch.ignores_checkout_instructions
            else {}
        )
        return {
            **chores,
            **unread,
            "CLAUDE_CONFIG_DIR": f"{self._dir}/config",
            # Commands the agent runs lose any credential-shaped variable Claude Code knows. On
            # Linux it needs bubblewrap; the supervisor turns it off where that cannot run.
            "CLAUDE_CODE_SUBPROCESS_ENV_SCRUB": "1",
            "DISABLE_AUTOUPDATER": "1",
            # A background task's end would start a turn nobody asked for; the platform's
            # process tools and ``wait_for`` do that work.
            "CLAUDE_CODE_DISABLE_BACKGROUND_TASKS": "1",
            "MCP_TOOL_TIMEOUT": str(_MCP_TOOL_TIMEOUT_MS),
            "IS_SANDBOX": "1",
        }

    def secret_fd_env(self) -> str | None:
        credential = self.launch.credential
        if credential is None:
            return None
        if credential.kind == "subscription":
            return "CLAUDE_CODE_OAUTH_TOKEN_FILE_DESCRIPTOR"
        return "CLAUDE_CODE_API_KEY_FILE_DESCRIPTOR"

    # -- turns ------------------------------------------------------------------------------

    @property
    def owes_answer(self) -> bool:
        return bool(self._unconsumed)

    def rebind(self, launch: HarnessLaunch, sink: HarnessSink) -> None:
        super().rebind(launch, sink)
        self._checklist = {str(t.get("id")): dict(t) for t in launch.checklist}

    async def start_turn(self, prompt: str, images: Sequence[CliImage] = ()) -> None:
        self._answers, self._interrupting, self._unconsumed = [], False, {}
        content: str | list[dict[str, Any]] = prompt
        if images:
            content = [
                *(
                    {
                        "type": "image",
                        "source": {"type": "base64", "media_type": i.mime, "data": i.data},
                    }
                    for i in images
                ),
                {"type": "text", "text": prompt},
            ]
        self._opening = await self._user_message(content, "")

    async def steer(self, key: str, text: str) -> bool:
        await self._user_message(text, key)
        return True

    async def interrupt(self) -> None:
        self._interrupting = True
        await self._control("interrupt")

    async def request_context_usage(self) -> None:
        await self._control("get_context_usage")

    async def _user_message(self, content: str | list[dict[str, Any]], key: str) -> str:
        sent = str(uuid.uuid4())
        self._unconsumed[sent] = key
        await self.sink.send(
            json.dumps(
                {"type": "user", "uuid": sent, "message": {"role": "user", "content": content}}
            )
        )
        return sent

    async def _control(self, subtype: str) -> None:
        request_id = f"majordome-{subtype}-{uuid.uuid4().hex[:8]}"
        self.awaiting_controls.add(request_id)
        await self.sink.send(
            json.dumps(
                {
                    "type": "control_request",
                    "request_id": request_id,
                    "request": {"subtype": subtype},
                }
            )
        )

    # -- the CLI's output -------------------------------------------------------------------

    async def on_line(self, line: str) -> TurnEnd | None:
        try:
            event = json.loads(line)
        except ValueError:
            return None
        if not isinstance(event, dict):
            return None
        kind = event.get("type")
        if kind == "system":
            await self._system(event)
        elif kind == "stream_event":
            await self._stream_event(event)
        elif kind == "assistant":
            await self._assistant(event)
        elif kind == "user":
            if event.get("isReplay"):
                await self._replayed(str(event.get("uuid") or ""))
            else:
                await self._tool_results(event)
        elif kind == "rate_limit_event":
            await self.sink.quota(quota_of(event.get("rate_limit_info") or {}))
        elif kind == "control_response":
            await self._control_response(event)
        elif kind == "result":
            return await self._result(event)
        return None

    async def _replayed(self, sent: str) -> None:
        if key := self._unconsumed.pop(sent, None):
            await self.sink.taken(key)

    async def _system(self, event: dict[str, Any]) -> None:
        subtype = event.get("subtype")
        if subtype == "init":
            if session_id := event.get("session_id"):
                await self.sink.thread(str(session_id))
            if model := event.get("model"):
                await self.sink.model_seen(str(model))
        elif subtype == "compact_boundary":
            meta = event.get("compact_metadata") or {}
            await self.sink.emit(
                "context_compacted",
                {
                    "by": self.kind,
                    "trigger": str(meta.get("trigger") or "auto"),
                    "tokens_before": int(meta.get("pre_tokens") or 0),
                    "tokens_after": 0,
                    "compacted_messages_count": 0,
                    "summary_status": "harness",
                },
            )

    async def _stream_event(self, event: dict[str, Any]) -> None:
        if event.get("parent_tool_use_id"):
            return  # a subagent's text is its own, never the turn's answer
        inner = event.get("event") or {}
        if inner.get("type") == "message_start":
            message = inner.get("message") or {}
            self._streaming_message = str(message.get("id") or "")
            if self._streaming_message:
                usage = dict(message.get("usage") or {})
                self._streamed_usage[self._streaming_message] = (
                    str(message.get("model") or ""),
                    usage,
                )
            return
        if inner.get("type") in ("message_delta", "message_stop"):
            await self._streamed_message_usage(inner)
            return
        if inner.get("type") != "content_block_delta":
            return
        delta = inner.get("delta") or {}
        if delta.get("type") == "text_delta" and delta.get("text"):
            if self._streaming_message:
                self._streamed_messages.add(self._streaming_message)
            await self.sink.emit("thought", {"delta": str(delta["text"]), "is_reasoning": False})
        elif delta.get("type") == "thinking_delta" and delta.get("thinking"):
            await self.sink.emit("thought", {"delta": str(delta["thinking"]), "is_reasoning": True})

    async def _assistant(self, event: dict[str, Any]) -> None:
        message = event.get("message") or {}
        message_id = str(message.get("id") or "")
        parent = event.get("parent_tool_use_id")
        model = str(message.get("model") or "")
        if model and not model.startswith("<"):
            await self.sink.model_seen(model)
        if message_id in self._streamed_usage:
            streamed_model, usage = self._streamed_usage[message_id]
            self._streamed_usage[message_id] = (streamed_model or model, usage)
        elif message_id and message_id not in self._usage_seen and message.get("usage"):
            self._usage_seen.add(message_id)
            await self._record_usage(model, message["usage"])
        for block in message.get("content") or []:
            if not isinstance(block, dict):
                continue
            if block.get("type") == "tool_use":
                await self._tool_started(block, parent)
            elif (
                block.get("type") == "text"
                and not parent
                and message_id not in self._streamed_messages
                and block.get("text")
            ):
                # No partial deltas for this message (an older CLI): show it whole.
                await self.sink.emit(
                    "thought", {"delta": str(block["text"]), "is_reasoning": False}
                )

    async def _streamed_message_usage(self, inner: dict[str, Any]) -> None:
        message_id = self._streaming_message or ""
        if message_id not in self._streamed_usage:
            return
        if inner.get("type") == "message_delta":
            self._streamed_usage[message_id][1].update(inner.get("usage") or {})
            return
        model, usage = self._streamed_usage.pop(message_id)
        if message_id not in self._usage_seen:
            self._usage_seen.add(message_id)
            await self._record_usage(model, usage)

    async def _record_usage(self, model: str, usage: dict[str, Any]) -> None:
        step = StepUsage(
            model=model,
            input_tokens=int(usage.get("input_tokens") or 0),
            output_tokens=int(usage.get("output_tokens") or 0),
            cache_read_tokens=int(usage.get("cache_read_input_tokens") or 0),
            cache_creation_tokens=int(usage.get("cache_creation_input_tokens") or 0),
            context_window=self._context_window,
        )
        self._last_context_tokens = step.prompt_tokens
        await self.sink.usage(step)

    async def _tool_started(self, block: dict[str, Any], parent: Any) -> None:
        call_id = str(block.get("id") or "")
        name = str(block.get("name") or "")
        raw = block.get("input")
        arguments: dict[str, Any] = raw if isinstance(raw, dict) else {}
        self._calls[call_id] = (name, arguments, str(parent) if parent else None, time.monotonic())
        shown = claude_display(name, arguments)
        payload = {"id": call_id, "name": shown.name, "arguments": json.dumps(shown.arguments)}
        if parent:
            await self.sink.emit(
                CHILD_TOOL_STARTED,
                {**payload, "subagent_id": str(parent), "parent_tool_call_id": str(parent)},
            )
            return
        await self.sink.emit("tool_call", payload)
        if name == "TodoWrite":
            await self.sink.emit("plan_updated", {"tasks": checklist_of(arguments.get("todos"))})

    async def _tool_results(self, event: dict[str, Any]) -> None:
        content = (event.get("message") or {}).get("content")
        if not isinstance(content, list):
            return
        for block in content:
            if not isinstance(block, dict) or block.get("type") != "tool_result":
                continue
            call_id = str(block.get("tool_use_id") or "")
            name, arguments, parent, started = self._calls.pop(
                call_id, ("", {}, None, time.monotonic())
            )
            shown = claude_display(name, arguments)
            failed = bool(block.get("is_error"))
            result = result_text(block.get("content"))
            call = claude_gate(name, arguments)
            if call is not None and (hook := await self.sink.after_tool(call, result)):
                result = f"{result}\n\n[post_tool hook failed] {hook}"
            payload = {
                "id": call_id,
                "name": shown.name,
                "arguments": json.dumps(shown.arguments),
                "result": clamp_output(result, max_bytes=MAX_SHOWN_RESULT_CHARS),
                "status": "error" if failed else "completed",
                "duration_ms": max(1, int((time.monotonic() - started) * 1000)),
            }
            if parent:
                await self.sink.emit(
                    CHILD_TOOL_COMPLETED,
                    {**payload, "subagent_id": parent, "parent_tool_call_id": parent},
                )
                continue
            await self.sink.emit("tool_completed", payload)
            if not failed:
                await self._task_changed(name, arguments, result)
            if name in _EDIT_TOOLS and not failed and shown.arguments.get("path"):
                await self.sink.file_changed(str(shown.arguments["path"]))

    async def _task_changed(self, name: str, arguments: dict[str, Any], result: str) -> None:
        """Claude Code's task tools keep the platform's checklist."""
        if name == "TaskCreate" and (made := _CREATED_TASK.search(result)):
            self._checklist[made[1]] = {
                "id": made[1],
                "title": str(arguments.get("subject") or ""),
                "status": "pending",
            }
        elif name == "TaskUpdate" and (task := self._checklist.get(str(arguments.get("taskId")))):
            status = str(arguments.get("status") or task.get("status"))
            if status == "deleted":
                del self._checklist[str(arguments.get("taskId"))]
            else:
                task["status"] = status
                task["title"] = str(arguments.get("subject") or task.get("title") or "")
        else:
            return
        await self.sink.emit(
            "plan_updated", {"tasks": [dict(task) for task in self._checklist.values()]}
        )

    async def _control_response(self, event: dict[str, Any]) -> None:
        response = event.get("response") or {}
        request_id = str(response.get("request_id") or "")
        self.awaiting_controls.discard(request_id)
        body = response.get("response")
        if request_id.startswith("majordome-get_context_usage") and isinstance(body, dict):
            await self.sink.emit("harness_context", context_breakdown(body))

    async def _result(self, event: dict[str, Any]) -> TurnEnd:
        for model, figures in (event.get("modelUsage") or {}).items():
            await self.sink.model_seen(str(model))
            if isinstance(figures, dict) and figures.get("contextWindow"):
                self._context_window = int(figures["contextWindow"])
        if expires := event.get("credential_expires_at"):
            await self.sink.quota({"expires_at": str(expires), "as_of": int(time.time())})
        return self._turn_end(event)

    def _turn_end(self, event: dict[str, Any]) -> TurnEnd:
        text = str(event.get("result") or "")
        # Whatever a result says after the platform interrupted it is the interruption
        # (``aborted_streaming`` while it wrote, ``aborted_tools`` while a tool ran), unless
        # the CLI had already completed everything it was asked.
        reason = str(event.get("terminal_reason") or "")
        finished = reason == "completed" and not self.owes_answer
        if reason.startswith("aborted") or (self._interrupting and not finished):
            return TurnEnd(answer=self._joined(text), interrupted=True)
        if event.get("is_error") or event.get("subtype") != "success":
            errors = "; ".join(str(e) for e in event.get("errors") or [])
            lost = bool(self.launch.thread_id) and (
                event.get("startup_failure_reason") == "resume_target_not_found"
                or _NO_THREAD in errors
            )
            return TurnEnd(
                error=(text or errors or str(event.get("subtype") or "error"))[:_MAX_ERROR_CHARS],
                error_kind=error_kind_of(event),
                lost_thread=lost,
            )
        if self._opening in self._unconsumed:
            # The end of a turn the CLI began by itself, before it took the person's message.
            return TurnEnd(answer=text, more=True)
        answer = self._joined(text)
        self._answers = [answer]
        return TurnEnd(answer=answer, more=self.owes_answer)

    def _joined(self, text: str) -> str:
        return "\n\n".join(part for part in (*self._answers, text) if part)


def result_text(content: Any) -> str:
    """A tool result's text, whatever its shape (a string or a list of blocks)."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for block in content:
            if isinstance(block, dict) and block.get("type") == "text":
                parts.append(str(block.get("text") or ""))
            elif isinstance(block, dict) and block.get("type") == "image":
                parts.append("[image]")
        return "\n".join(parts)
    return "" if content is None else str(content)


def checklist_of(todos: Any) -> list[dict[str, Any]]:
    """Claude Code's TodoWrite list as the platform's checklist."""
    tasks = []
    for index, todo in enumerate(todos if isinstance(todos, list) else []):
        if not isinstance(todo, dict):
            continue
        status = str(todo.get("status") or "pending")
        tasks.append(
            {
                "id": str(todo.get("id") or index + 1),
                "title": str(todo.get("content") or todo.get("activeForm") or ""),
                "status": status
                if status in ("pending", "in_progress", "completed")
                else "pending",
            }
        )
    return tasks


def quota_of(info: dict[str, Any]) -> HarnessQuota:
    """A ``rate_limit_event``'s windows as the platform keeps them (utilisation in percent)."""
    windows: dict[str, QuotaWindow] = {}
    for name, window in (info.get("unifiedWindows") or {}).items():
        if not isinstance(window, dict):
            continue
        entry: QuotaWindow = {"status": str(window.get("status") or "allowed")}
        if window.get("utilization") is not None:
            entry["utilization"] = round(float(window["utilization"]) * 100, 1)
        if window.get("resetsAt"):
            entry["resets_at"] = int(window["resetsAt"])
        windows[str(name)] = entry
    if not windows and info.get("rateLimitType"):
        window_entry: QuotaWindow = {"status": str(info.get("status") or "allowed")}
        if info.get("resetsAt"):
            window_entry["resets_at"] = int(info["resetsAt"])
        windows[str(info["rateLimitType"])] = window_entry
    quota: HarnessQuota = {"windows": windows, "as_of": int(time.time())}
    if info.get("overageStatus"):
        quota["overage"] = str(info["overageStatus"])
    return quota


def context_breakdown(body: dict[str, Any]) -> dict[str, Any]:
    """``get_context_usage`` as the trace keeps it (categories without the grid)."""
    return {
        "total_tokens": int(body.get("totalTokens") or 0),
        "max_tokens": int(body.get("maxTokens") or 0),
        "percentage": body.get("percentage"),
        "categories": [
            {
                "name": str(c.get("name") or ""),
                "tokens": int(c.get("tokens") or 0),
                "kind": str(c.get("kind") or ""),
            }
            for c in body.get("categories") or []
            if isinstance(c, dict)
        ],
    }


def error_kind_of(event: dict[str, Any]) -> str | None:
    """The platform's ``error_kind`` for a failed result."""
    status = event.get("api_error_status")
    text = str(event.get("result") or "").lower()
    if status in (401, 403) or "invalid api key" in text or ("oauth" in text and "expired" in text):
        return "harness_auth"
    if status == 429 or "usage limit" in text or "rate limit" in text:
        return "harness_limit"
    if "model" in text and ("not exist" in text or "may not have access" in text):
        return "model_not_allowed"
    return None
