"""Codex (``codex app-server``) over JSON-RPC, as a turn's agent loop.

The requests and notifications are those of the pinned Codex, which the contract tests run
against (``tests/contract/test_harness_cli_contract.py``); reads stay tolerant, so a missing
field degrades what the cockpit shows, never the turn. The API key goes over the app-server's
own stdin (``account/login/start``) with an ephemeral credential store, so no variable,
argument or file holds it. A member's runner without a key uses their ``codex login`` file.
"""

from __future__ import annotations

import itertools
import json
import re
import time
from collections.abc import Sequence
from typing import Any

from agent_core.harness.cli_tools import (
    BRIDGE_PREFIX,
    PlatformCall,
    bridge_tool_name,
    codex_gate,
)
from agent_core.harness.protocol import (
    MAX_SHOWN_RESULT_CHARS,
    CliAdapter,
    CliImage,
    HarnessSink,
    StepUsage,
    TurnEnd,
)
from agent_core.tools.clamp import clamp_output
from specifications.interfaces.harness import (
    HARNESS_MCP_SERVER,
    HarnessFile,
    HarnessLaunch,
    HarnessQuota,
    QuotaWindow,
)

_FILE_HEADER = re.compile(r"^diff --git a/(\S+) b/(\S+)", re.MULTILINE)
# A platform tool may wait for a person: Codex gives up after five minutes unless told.
_MCP_TOOL_TIMEOUT_SECONDS = 24 * 60 * 60
# Codex's own tools an agent's tool list turns off, by the Claude Code name the launch uses.
_FEATURES_OF: dict[str, tuple[str, ...]] = {
    "Bash": ("shell_tool", "unified_exec"),
    "Read": ("view_image",),
}


class CodexAdapter(CliAdapter):
    kind = "codex"
    supports_steering = True
    # An interrupted turn leaves its commands running: only ending the process stops them.
    stops_commands = False

    def __init__(self, launch: HarnessLaunch, sink: HarnessSink) -> None:
        super().__init__(launch, sink)
        self._ids = itertools.count(1)
        self._pending: dict[int, str] = {}
        self._thread_id: str | None = launch.thread_id
        self._turn_id: str | None = None
        self._ready = False
        self._queued: tuple[str, tuple[CliImage, ...]] | None = None
        self._answer = ""
        # Steering requests sent and not answered, then accepted and not yet in the turn.
        self._steering: dict[int, str] = {}
        self._steered: set[str] = set()
        # What each file's part of the turn's diff looked like when it was last shown.
        self._diffs: dict[str, str] = {}
        self._items: dict[str, tuple[str, dict[str, Any], float]] = {}

    # -- start -------------------------------------------------------------------------

    @property
    def _home(self) -> str:
        return f"{self.launch.home}/codex"

    def config_files(self, mcp_command: list[str]) -> list[HarnessFile]:
        launch = self.launch
        disabled = [
            feature
            for tool, features in _FEATURES_OF.items()
            if tool in launch.disallowed_cli_tools
            for feature in features
        ]
        # A key arrives over stdin and stays in memory; without one Codex uses the ``codex
        # login`` the runner put in its home, which only the file store reads.
        keyed = launch.credential is not None and launch.credential.kind == "api_key"
        store = "ephemeral" if keyed else "file"
        # ``approval_policy`` is not written here: each thread and turn states it, and Codex
        # refuses to start on a configuration that names ``untrusted``.
        lines = [
            f"model = {json.dumps(launch.model)}",
            'model_provider = "openai"',
            f'cli_auth_credentials_store = "{store}"',
            # The persona, in Codex's own home, is not a project document: it stays.
            *(["project_doc_max_bytes = 0"] if launch.ignores_checkout_instructions else []),
            # Codex searches without asking, so the gate never sees it.
            *(['web_search = "disabled"'] if "WebSearch" in launch.disallowed_cli_tools else []),
            "",
            "[shell_environment_policy]",
            'inherit = "core"',
            "ignore_default_excludes = false",
            "",
            *(["[features]", *(f"{name} = false" for name in disabled), ""] if disabled else []),
            f"[mcp_servers.{HARNESS_MCP_SERVER}]",
            f"command = {json.dumps(mcp_command[0])}",
            f"args = {json.dumps(mcp_command[1:])}",
            f"tool_timeout_sec = {_MCP_TOOL_TIMEOUT_SECONDS}",
            # The registry gates each platform call itself when it runs.
            'default_tools_approval_mode = "approve"',
        ]
        skills = sorted({f.path for f in launch.files if f.path.startswith("skills/")})
        for path in skills:
            if path.endswith("/SKILL.md"):
                lines += [
                    "",
                    "[[skills.config]]",
                    f"path = {json.dumps(self.place(path))}",
                    "enabled = true",
                ]
        return [
            HarnessFile(f"{self._home}/config.toml", "\n".join(lines) + "\n"),
            HarnessFile(f"{self._home}/AGENTS.md", launch.instructions),
        ]

    def argv(self, mcp_command: list[str]) -> list[str]:
        return [f"{self.launch.tools_dir}/bin/codex", "app-server", "--listen", "stdio://"]

    def env(self) -> dict[str, str]:
        return {"CODEX_HOME": self._home, "CODEX_NON_INTERACTIVE": "1"}

    async def begin(self) -> None:
        await self._request(
            "initialize",
            {"clientInfo": {"name": "majordome", "title": "Majordome", "version": "1"}},
        )

    # -- turns ------------------------------------------------------------------------------

    async def start_turn(self, prompt: str, images: Sequence[CliImage] = ()) -> None:
        self._answer, self._turn_id = "", None
        self._steering.clear()
        self._steered.clear()
        self._diffs.clear()
        if not self._ready:
            self._queued = (prompt, tuple(images))
            return
        await self._turn(prompt, images)

    async def _turn(self, prompt: str, images: Sequence[CliImage]) -> None:
        params: dict[str, Any] = {
            "threadId": self._thread_id,
            "input": [
                {"type": "text", "text": prompt},
                *({"type": "image", "url": f"data:{i.mime};base64,{i.data}"} for i in images),
            ],
            "model": self.launch.model,
            "approvalPolicy": self._approval_policy,
            "sandboxPolicy": {
                "type": "readOnly" if self.permission_mode == "plan" else "dangerFullAccess"
            },
        }
        if effort := self.launch.spec.reasoning_effort:
            params["effort"] = effort
        await self._request("turn/start", params)

    async def steer(self, key: str, text: str) -> bool:
        if not self._thread_id or not self._turn_id:
            return False
        request_id = await self._request(
            "turn/steer",
            {
                "threadId": self._thread_id,
                "expectedTurnId": self._turn_id,
                "clientUserMessageId": key,
                "input": [{"type": "text", "text": text}],
            },
        )
        self._steering[request_id] = key
        return True

    async def interrupt(self) -> None:
        if self._thread_id and self._turn_id:
            await self._request(
                "turn/interrupt", {"threadId": self._thread_id, "turnId": self._turn_id}
            )

    async def _request(self, method: str, params: dict[str, Any]) -> int:
        request_id = next(self._ids)
        self._pending[request_id] = method
        await self.sink.send(
            json.dumps({"jsonrpc": "2.0", "id": request_id, "method": method, "params": params})
        )
        return request_id

    async def _notify(self, method: str, params: dict[str, Any] | None = None) -> None:
        message: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            message["params"] = params
        await self.sink.send(json.dumps(message))

    async def _reply(self, request_id: Any, result: dict[str, Any]) -> None:
        await self.sink.send(json.dumps({"jsonrpc": "2.0", "id": request_id, "result": result}))

    # -- the CLI's output -------------------------------------------------------------------

    async def on_line(self, line: str) -> TurnEnd | None:
        try:
            message = json.loads(line)
        except ValueError:
            return None
        if not isinstance(message, dict):
            return None
        method = message.get("method")
        if method and "id" in message:
            await self._server_request(message["id"], str(method), message.get("params") or {})
            return None
        if method:
            return await self._notification(str(method), message.get("params") or {})
        if "id" in message:
            return await self._response(message)
        return None

    async def _response(self, message: dict[str, Any]) -> TurnEnd | None:
        method = (
            self._pending.pop(int(message["id"]), "") if str(message.get("id")).isdigit() else ""
        )
        if "error" in message:
            if method == "turn/steer":
                await self.sink.refused(self._steering.pop(int(message["id"]), ""))
                return None
            error = message.get("error") or {}
            text = str(error.get("message") or error)
            if method in ("account/login/start", "initialize"):
                return TurnEnd(error=f"Codex sign-in failed: {text}", error_kind="harness_auth")
            if method in ("thread/start", "thread/resume", "turn/start"):
                kind = _kind_of(text)
                # The thread is gone: the engine starts a new one with the whole conversation.
                return TurnEnd(
                    error=f"Codex refused {method}: {text}",
                    error_kind=kind,
                    lost_thread=method == "thread/resume" and kind is None,
                )
            return None
        if method == "turn/steer":
            self._steered.add(self._steering.pop(int(message["id"]), ""))
            return None
        result = message.get("result") or {}
        if method == "initialize":
            await self._notify("initialized")
            credential = self.launch.credential
            if credential is not None and credential.kind == "api_key":
                await self._request(
                    "account/login/start", {"type": "apiKey", "apiKey": credential.secret}
                )
            else:
                await self._start_thread()
        elif method == "account/login/start":
            await self._start_thread()
        elif method in ("thread/start", "thread/resume"):
            thread = result.get("thread") or {}
            self._thread_id = str(
                thread.get("id") or result.get("threadId") or self._thread_id or ""
            )
            if self._thread_id:
                await self.sink.thread(self._thread_id)
            if model := thread.get("model") or result.get("model"):
                await self.sink.model_seen(str(model))
            self._ready = True
            if self._queued is not None:
                (prompt, images), self._queued = self._queued, None
                await self._turn(prompt, images)
        elif method == "turn/start":
            turn = result.get("turn") or {}
            self._turn_id = str(turn.get("id") or self._turn_id or "")
        return None

    @property
    def _approval_policy(self) -> str:
        """When Codex asks the platform, which applies the permission mode and the hooks.

        ``untrusted`` sends every command and patch but Codex's own read-only commands, in
        ``bypass`` too: nobody is asked there, but the organization's hooks still run.
        ``on-request`` lets Codex run what its sandbox contains, so it is for ``plan``'s
        read-only sandbox alone: with full access it would ask for next to nothing.
        """
        return "on-request" if self.permission_mode == "plan" else "untrusted"

    async def _start_thread(self) -> None:
        # Stated on a resumed thread too, which would otherwise keep the ones it was saved with.
        params: dict[str, Any] = {
            "model": self.launch.model,
            "cwd": self.launch.workdir,
            "approvalPolicy": self._approval_policy,
            "sandbox": "read-only" if self.permission_mode == "plan" else "danger-full-access",
        }
        if self._thread_id:
            await self._request("thread/resume", {"threadId": self._thread_id, **params})
        else:
            await self._request("thread/start", params)

    async def _server_request(self, request_id: Any, method: str, params: dict[str, Any]) -> None:
        params = self._with_item(params)
        if method.endswith("commandExecution/requestApproval"):
            await self._decide(request_id, codex_gate("command", params))
        elif method.endswith("fileChange/requestApproval"):
            await self._decide(request_id, codex_gate("file_change", params))
        elif method.endswith("requestApproval"):
            await self._decide(
                request_id, codex_gate(method.split("/")[1] if "/" in method else method, params)
            )
        elif method.startswith("mcpServer/elicitation"):
            await self._reply(request_id, {"action": "decline"})
        else:
            await self.sink.send(
                json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": request_id,
                        "error": {"code": -32601, "message": f"{method} is not supported here"},
                    }
                )
            )

    def _with_item(self, params: dict[str, Any]) -> dict[str, Any]:
        """A request names its item and may carry neither the command nor the change: they are
        in the item announced before it, and the gates and hooks judge the whole call."""
        started = self._items.get(str(params.get("itemId") or ""))
        if started is None:
            return params
        return {**started[1], **{k: v for k, v in params.items() if v not in (None, "", [], {})}}

    async def _decide(self, request_id: Any, call: Any) -> None:
        refusal = await self.sink.gate(call)
        await self._reply(request_id, {"decision": "accept" if refusal is None else "decline"})

    async def _notification(self, method: str, params: dict[str, Any]) -> TurnEnd | None:
        if method == "item/agentMessage/delta":
            delta = str(params.get("delta") or "")
            self._answer += delta
            await self.sink.emit("thought", {"delta": delta, "is_reasoning": False})
        elif method.startswith("item/reasoning") and method.endswith("Delta"):
            await self.sink.emit(
                "thought", {"delta": str(params.get("delta") or ""), "is_reasoning": True}
            )
        elif method == "item/started":
            await self._item_started(params.get("item") or {})
        elif method == "item/completed":
            await self._item_completed(params.get("item") or {})
        elif method == "turn/started":
            self._turn_id = str((params.get("turn") or {}).get("id") or self._turn_id or "")
        elif method == "turn/plan/updated":
            await self.sink.emit("plan_updated", {"tasks": _checklist(params.get("plan"))})
        elif method == "turn/diff/updated":
            # The turn's whole diff every time: only the files whose part changed are shown.
            for path, part in _diff_parts(str(params.get("diff") or "")).items():
                if self._diffs.get(path) != part:
                    self._diffs[path] = part
                    await self.sink.file_changed(path)
        elif method == "thread/tokenUsage/updated":
            await self._usage(params)
        elif method == "account/rateLimits/updated":
            await self.sink.quota(_quota(params.get("rateLimits") or params))
        elif method == "turn/completed":
            turn = params.get("turn") or {}
            if self._turn_id and turn.get("id") and str(turn["id"]) != self._turn_id:
                return None  # another turn's end
            return self._turn_end(turn)
        return None

    async def _item_started(self, item: dict[str, Any]) -> None:
        shown = _shown(item)
        if shown is None:
            return
        item_id = str(item.get("id") or "")
        self._items[item_id] = (shown[0], shown[1], time.monotonic())
        await self.sink.emit(
            "tool_call", {"id": item_id, "name": shown[0], "arguments": json.dumps(shown[1])}
        )

    async def _item_completed(self, item: dict[str, Any]) -> None:
        if item.get("type") == "userMessage":
            key = str(item.get("clientId") or "")
            if key and (key in self._steered or key in self._steering.values()):
                self._steered.discard(key)
                await self.sink.taken(key)
            return
        if item.get("type") == "agentMessage" and item.get("text"):
            self._answer = str(item["text"])
            return
        item_id = str(item.get("id") or "")
        if item_id not in self._items:
            return
        name, arguments, started = self._items.pop(item_id)
        output = item.get("aggregatedOutput") or item.get("output") or item.get("result") or ""
        status = str(item.get("status") or "completed")
        failed = status in ("failed", "declined") or (item.get("exitCode") not in (None, 0))
        result = output if isinstance(output, str) else json.dumps(output)
        if (call := _done(item)) is not None and (hook := await self.sink.after_tool(call, result)):
            result = f"{result}\n\n[post_tool hook failed] {hook}"
        await self.sink.emit(
            "tool_completed",
            {
                "id": item_id,
                "name": name,
                "arguments": json.dumps(arguments),
                "result": clamp_output(result, max_bytes=MAX_SHOWN_RESULT_CHARS),
                "status": "error" if failed else "completed",
                "duration_ms": max(1, int((time.monotonic() - started) * 1000)),
            },
        )

    async def _usage(self, params: dict[str, Any]) -> None:
        usage = params.get("tokenUsage") or params
        last = usage.get("last") or usage.get("lastTokenUsage") or {}
        if not isinstance(last, dict) or not last:
            return
        cached = int(last.get("cachedInputTokens") or 0)
        await self.sink.usage(
            StepUsage(
                model=self.launch.model,
                input_tokens=max(0, int(last.get("inputTokens") or 0) - cached),
                output_tokens=int(last.get("outputTokens") or 0),
                cache_read_tokens=cached,
                context_window=int(usage.get("modelContextWindow") or 0),
            )
        )

    def _turn_end(self, turn: dict[str, Any]) -> TurnEnd:
        status = str(turn.get("status") or "completed")
        self._turn_id = None
        if status == "interrupted":
            return TurnEnd(answer=self._answer, interrupted=True)
        if status == "failed":
            error = turn.get("error") or {}
            text = str(error.get("message") if isinstance(error, dict) else error or "Codex failed")
            return TurnEnd(error=text, error_kind=_kind_of(json.dumps(error)))
        return TurnEnd(answer=self._answer)


def _shown(item: dict[str, Any]) -> tuple[str, dict[str, Any]] | None:
    kind = item.get("type")
    if kind == "commandExecution":
        command = item.get("command")
        if isinstance(command, list):
            command = " ".join(str(part) for part in command)
        return "bash_exec", {"command": str(command or ""), "cwd": str(item.get("cwd") or "")}
    if kind == "fileChange":
        return "apply_patch", {"changes": item.get("changes") or []}
    if kind == "mcpToolCall":
        server, tool = str(item.get("server") or ""), str(item.get("tool") or "")
        name = bridge_tool_name(tool) if server == HARNESS_MCP_SERVER else f"mcp__{server}__{tool}"
        if name.startswith(BRIDGE_PREFIX):
            name = name[len(BRIDGE_PREFIX) :]
        arguments = item.get("arguments")
        return name, arguments if isinstance(arguments, dict) else {}
    if kind == "webSearch":
        return "web_search", {"query": str(item.get("query") or "")}
    return None


def _done(item: dict[str, Any]) -> PlatformCall | None:
    """One of Codex's own actions that ran, as the platform judges it; ``None`` for any other
    item, and for one that was declined."""
    if item.get("status") == "declined":
        return None
    if item.get("type") == "commandExecution":
        return codex_gate("command", item)
    if item.get("type") == "fileChange":
        return codex_gate("file_change", item)
    return None


def _checklist(plan: Any) -> list[dict[str, Any]]:
    tasks = []
    for index, step in enumerate(plan if isinstance(plan, list) else []):
        if not isinstance(step, dict):
            continue
        status = str(step.get("status") or "pending").replace("inProgress", "in_progress")
        tasks.append(
            {
                "id": str(index + 1),
                "title": str(step.get("step") or step.get("title") or ""),
                "status": status
                if status in ("pending", "in_progress", "completed")
                else "pending",
            }
        )
    return tasks


def _diff_parts(diff: str) -> dict[str, str]:
    """Each changed file's part of a unified git diff."""
    headers = list(_FILE_HEADER.finditer(diff))
    ends = [*(h.start() for h in headers[1:]), len(diff)]
    parts: dict[str, str] = {}
    for header, end in zip(headers, ends, strict=False):
        parts[header.group(2)] = parts.get(header.group(2), "") + diff[header.start() : end]
    return parts


def _quota(limits: dict[str, Any]) -> HarnessQuota:
    windows: dict[str, QuotaWindow] = {}
    for name in ("primary", "secondary"):
        window = limits.get(name)
        if not isinstance(window, dict):
            continue
        entry: QuotaWindow = {"status": "allowed"}
        if window.get("usedPercent") is not None:
            entry["utilization"] = float(window["usedPercent"])
        resets = window.get("resetsAt") or window.get("resetsInSeconds")
        if isinstance(resets, int | float):
            entry["resets_at"] = int(resets if resets > 1_000_000_000 else time.time() + resets)
        windows[name] = entry
    quota: HarnessQuota = {"windows": windows, "as_of": int(time.time())}
    if plan := limits.get("planType"):
        quota["plan"] = str(plan)
    return quota


def _kind_of(text: str) -> str | None:
    lowered = text.lower()
    if "usagelimit" in lowered or "usage limit" in lowered or "rate limit" in lowered:
        return "harness_limit"
    if "unauthorized" in lowered or "401" in lowered or "api key" in lowered:
        return "harness_auth"
    return None
