"""A scripted stand-in for Claude Code's headless mode (``claude -p`` over stream-json).

It speaks the shapes observed on Claude Code 2.1.333 (``system/init``, ``stream_event`` deltas,
``assistant`` and ``user`` messages, ``rate_limit_event``, ``result``, ``control_response``),
reads its credential from the descriptor its ``*_FILE_DESCRIPTOR`` variable names, and is a real
MCP client of the ``majordome`` server in its ``--mcp-config``: it asks the permission-prompt tool
before acting, as the CLI does. Tests drive it with a script (``MAJORDOME_FAKE_CLI_SCRIPT``) and
read what it received from a log (``MAJORDOME_FAKE_CLI_LOG``).

Script: ``{"session_id": str, "turns": [[step, ...], ...]}``; a step is one of
``{"say": text}``, ``{"tool": name, "input": {...}, "result": text}``,
``{"mcp": tool, "input": {...}}``, ``{"rate_limit": {...}}``, ``{"model": id}`` (a message
from another model), ``{"wait_for_steer": true}``, ``{"answer": text}`` (the turn's result) and
``{"refused": {"status": 401, "text": ...}}`` (the API refused the credential: an error result).

As the CLI does with ``--replay-user-messages``, it echoes a message when it takes it into a
turn. For the CLI's harder behaviours: ``{"wait_for_late": true}`` (a message that arrives too
late for this turn: it starts one of its own after the result), ``{"unasked_after": [step, ...]}``
(a turn the CLI starts by itself once this one ended), ``{"stubborn": seconds}`` (an interrupt
is ignored) and ``{"abort_tools": true}`` (interrupted while a tool ran). A script with
``"lost_thread": true`` refuses ``--resume``, as a CLI whose state is gone. In
``bypassPermissions`` mode it asks only about the tools its settings list under
``permissions.ask``, as the CLI does; ``{"usage": output_tokens}`` makes the following messages
cost that much.
"""

from __future__ import annotations

import itertools
import json
import os
import queue
import subprocess
import sys
import threading
import time
from typing import Any

# Tools the CLI runs without asking in its default mode.
READ_ONLY = {"Read", "Glob", "Grep", "LS", "TodoWrite", "WebFetch", "WebSearch"}
READ_ONLY |= {"TaskCreate", "TaskUpdate"}
_ids = itertools.count(1)


def _local(path: str) -> str:
    root = os.environ.get("MAJORDOME_FAKE_SANDBOX_ROOT", "")
    return os.path.join(root, path.lstrip("/")) if root and path.startswith("/") else path


def _arg(argv: list[str], name: str) -> str | None:
    return argv[argv.index(name) + 1] if name in argv and argv.index(name) + 1 < len(argv) else None


def _log(entry: dict[str, Any]) -> None:
    path = os.environ.get("MAJORDOME_FAKE_CLI_LOG")
    if path:
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(entry) + "\n")


def _emit(event: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(event) + "\n")
    sys.stdout.flush()


class McpClient:
    """A stdio MCP client of the server the CLI was configured with."""

    def __init__(self, command: str, args: list[str]) -> None:
        self.process = subprocess.Popen(
            [command, *args], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True
        )
        self.call(
            "initialize",
            {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "fake"}},
        )
        self._notify("notifications/initialized")
        self.tools = [t["name"] for t in self.call("tools/list", {}).get("tools", [])]

    def _notify(self, method: str) -> None:
        assert self.process.stdin is not None
        self.process.stdin.write(json.dumps({"jsonrpc": "2.0", "method": method}) + "\n")
        self.process.stdin.flush()

    def call(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        assert self.process.stdin is not None and self.process.stdout is not None
        request_id = next(_ids)
        self.process.stdin.write(
            json.dumps({"jsonrpc": "2.0", "id": request_id, "method": method, "params": params})
            + "\n"
        )
        self.process.stdin.flush()
        while True:
            line = self.process.stdout.readline()
            if not line:
                return {"error": "closed"}
            message = json.loads(line)
            if message.get("id") == request_id:
                return message.get("result") or {"error": message.get("error")}

    def tool(self, name: str, arguments: dict[str, Any]) -> tuple[str, bool]:
        result = self.call("tools/call", {"name": name, "arguments": arguments})
        text = "".join(block.get("text", "") for block in result.get("content", []))
        return text, bool(result.get("isError"))


class FakeClaude:
    def __init__(self, argv: list[str]) -> None:
        self.argv = argv
        self.model = _arg(argv, "--model") or "claude-sonnet-5-5"
        with open(os.environ["MAJORDOME_FAKE_CLI_SCRIPT"], encoding="utf-8") as handle:
            self.script = json.load(handle)
        self.turn_index = 0
        self.inbox: queue.Queue[dict[str, Any]] = queue.Queue()
        self.mcp: McpClient | None = None
        self.permission_tool = _arg(argv, "--permission-prompt-tool")
        self.steered = False
        self.backlog: list[dict[str, Any]] = []
        self.abort_reason = "aborted_streaming"
        self.unasked: list[dict[str, Any]] = []
        self.output_tokens = 4
        self.asked: set[str] = set()

    def start(self) -> None:
        secret = None
        for variable in (
            "CLAUDE_CODE_OAUTH_TOKEN_FILE_DESCRIPTOR",
            "CLAUDE_CODE_API_KEY_FILE_DESCRIPTOR",
        ):
            if os.environ.get(variable):
                secret = os.read(int(os.environ[variable]), 4096).decode()
                os.close(int(os.environ[variable]))
                _log({"secret_from": variable, "secret": secret})
        _log(
            {
                "argv": self.argv,
                "env_has_secret": bool(secret) and any(secret in v for v in os.environ.values()),
                "scrub": os.environ.get("CLAUDE_CODE_SUBPROCESS_ENV_SCRUB"),
                "no_claude_md": os.environ.get("CLAUDE_CODE_DISABLE_CLAUDE_MDS"),
                "small_model": os.environ.get("ANTHROPIC_DEFAULT_HAIKU_MODEL"),
            }
        )
        if settings := _arg(self.argv, "--settings"):
            with open(_local(settings), encoding="utf-8") as handle:
                self.asked = set(json.load(handle).get("permissions", {}).get("ask", []))
        config_path = _arg(self.argv, "--mcp-config")
        if config_path:
            with open(_local(config_path), encoding="utf-8") as handle:
                server = json.load(handle)["mcpServers"]["majordome"]
            self.mcp = McpClient(server["command"], server["args"])
            _log({"mcp_tools": self.mcp.tools})
        threading.Thread(target=self._read_stdin, daemon=True).start()
        if self.script.get("lost_thread") and "--resume" in self.argv:
            return
        _emit(
            {
                "type": "system",
                "subtype": "init",
                "session_id": self.script.get("session_id", "fake-thread-1"),
                "model": self.model,
            }
        )

    def _read_stdin(self) -> None:
        for line in sys.stdin:
            if line.strip():
                self.inbox.put(json.loads(line))
        self.inbox.put({"type": "eof"})

    def run(self) -> None:
        self.start()
        while True:
            message = self.backlog.pop(0) if self.backlog else self.inbox.get()
            if message.get("type") == "eof":
                return
            if message.get("type") == "control_request":
                self._control(message)
            elif message.get("type") == "user":
                if self.script.get("lost_thread") and "--resume" in self.argv:
                    return self._no_thread()
                _log({"user": message["message"]["content"]})
                self._replay(message)
                self._turn()
                if self.unasked:
                    time.sleep(0.3)
                    steps, self.unasked = self.unasked, []
                    self._turn(steps)

    def _replay(self, message: dict[str, Any]) -> None:
        _emit({**message, "isReplay": True})

    def _no_thread(self) -> None:
        thread = _arg(self.argv, "--resume")
        _emit(
            {
                "type": "result",
                "subtype": "error_during_execution",
                "is_error": True,
                "startup_failure_reason": "resume_target_not_found",
                "errors": [f"No conversation found with session ID: {thread}"],
                "modelUsage": {},
            }
        )

    def _control(self, message: dict[str, Any]) -> bool:
        subtype = message["request"]["subtype"]
        body: dict[str, Any] = {}
        if subtype == "get_context_usage":
            body = {
                "totalTokens": 1200,
                "maxTokens": 200000,
                "percentage": 1,
                "categories": [{"name": "Messages", "tokens": 1200, "kind": "used"}],
            }
        _emit(
            {
                "type": "control_response",
                "response": {
                    "subtype": "success",
                    "request_id": message["request_id"],
                    "response": body,
                },
            }
        )
        return subtype == "interrupt"

    def _pending_interrupt(self, block: bool = False) -> bool:
        """Handle what arrived on stdin; True when it was an interrupt."""
        while True:
            try:
                message = self.inbox.get(block=block, timeout=30 if block else None)
            except queue.Empty:
                return False
            if message.get("type") == "control_request":
                if self._control(message):
                    return True
                continue
            if message.get("type") == "user":
                _log({"steer": message["message"]["content"]})
                self._replay(message)
                self.steered = True
                return False
            if not block:
                continue
            return False

    def _turn(self, steps: list[dict[str, Any]] | None = None) -> None:
        if steps is None:
            turns = self.script.get("turns", [])
            steps = turns[self.turn_index] if self.turn_index < len(turns) else [{"answer": "ok"}]
            self.turn_index += 1
        answer = ""
        self.abort_reason = "aborted_streaming"
        for step in steps:
            if "wait_for_steer" in step:
                if not self.steered and self._pending_interrupt(block=True):
                    return self._interrupted()
                continue
            if "wait_for_late" in step:
                self.backlog.append(self.inbox.get(timeout=30))
                _log({"late": True})
                continue
            if self.inbox.qsize() and not self.backlog and self._pending_interrupt():
                return self._interrupted()
            if "unasked_after" in step:
                self.unasked = step["unasked_after"]
            elif "usage" in step:
                self.output_tokens = step["usage"]
            elif "stubborn" in step:
                time.sleep(step["stubborn"])
            elif "abort_tools" in step:
                self.abort_reason = "aborted_tools"
            elif "say" in step:
                self._say(step["say"])
            elif "tool" in step:
                self._tool(step["tool"], step.get("input", {}), step.get("result", "done"))
            elif "mcp" in step:
                self._mcp(step["mcp"], step.get("input", {}))
            elif "rate_limit" in step:
                _emit({"type": "rate_limit_event", "rate_limit_info": step["rate_limit"]})
            elif "model" in step:
                self._message(step["model"], [{"type": "text", "text": "..."}])
            elif "answer" in step:
                answer = step["answer"]
            elif "refused" in step:
                return self._refused(step["refused"])
        _emit(
            {
                "type": "result",
                "subtype": "success",
                "is_error": False,
                "terminal_reason": "completed",
                "result": answer,
                "modelUsage": {
                    self.model: {
                        "inputTokens": 10,
                        "outputTokens": 5,
                        "costUSD": 0.01,
                        "contextWindow": 200000,
                    }
                },
                "credential_expires_at": "2027-01-01T00:00:00Z",
            }
        )

    def _refused(self, refusal: dict[str, Any]) -> None:
        text = str(refusal.get("text") or "Invalid bearer token")
        status = int(refusal.get("status") or 401)
        _emit(
            {
                "type": "result",
                "subtype": "success",
                "is_error": True,
                "api_error_status": status,
                "result": f"Failed to authenticate. API Error: {status} {text}",
                "modelUsage": {},
            }
        )

    def _interrupted(self) -> None:
        _emit(
            {
                "type": "result",
                "subtype": "error_during_execution",
                "is_error": False,
                "terminal_reason": self.abort_reason,
                "result": "",
            }
        )

    def _message(self, model: str, content: list[dict[str, Any]]) -> str:
        message_id = f"msg_{next(_ids)}"
        usage = {
            "input_tokens": 3,
            "output_tokens": self.output_tokens,
            "cache_read_input_tokens": 100,
            "cache_creation_input_tokens": 20,
        }
        _emit(
            {
                "type": "assistant",
                "message": {"id": message_id, "model": model, "content": content, "usage": usage},
                "parent_tool_use_id": None,
            }
        )
        return message_id

    def _say(self, text: str) -> None:
        message_id = f"msg_{next(_ids)}"
        _emit(
            {
                "type": "stream_event",
                "event": {"type": "message_start", "message": {"id": message_id}},
                "parent_tool_use_id": None,
            }
        )
        _emit(
            {
                "type": "stream_event",
                "event": {
                    "type": "content_block_delta",
                    "delta": {"type": "text_delta", "text": text},
                },
                "parent_tool_use_id": None,
            }
        )
        usage = {
            "input_tokens": 3,
            "output_tokens": self.output_tokens,
            "cache_read_input_tokens": 100,
            "cache_creation_input_tokens": 20,
        }
        _emit(
            {
                "type": "assistant",
                "message": {
                    "id": message_id,
                    "model": self.model,
                    "content": [{"type": "text", "text": text}],
                    "usage": usage,
                },
                "parent_tool_use_id": None,
            }
        )
        for inner in ({"type": "message_delta", "usage": usage}, {"type": "message_stop"}):
            _emit({"type": "stream_event", "event": inner, "parent_tool_use_id": None})

    def _tool(self, name: str, arguments: dict[str, Any], result: str) -> None:
        call_id = f"toolu_{next(_ids)}"
        self._message(
            self.model, [{"type": "tool_use", "id": call_id, "name": name, "input": arguments}]
        )
        allowed, reason = True, ""
        bypass = _arg(self.argv, "--permission-mode") == "bypassPermissions"
        asks = name in self.asked or (not bypass and name not in READ_ONLY)
        if self.mcp is not None and self.permission_tool and asks:
            text, _ = self.mcp.tool(
                "approve", {"tool_name": name, "input": arguments, "tool_use_id": call_id}
            )
            decision = json.loads(text)
            _log({"approve": name, "decision": decision})
            allowed = decision.get("behavior") == "allow"
            reason = decision.get("message", "")
        content = result if allowed else reason
        _emit(
            {
                "type": "user",
                "message": {
                    "content": [
                        {
                            "type": "tool_result",
                            "tool_use_id": call_id,
                            "content": content,
                            "is_error": not allowed,
                        }
                    ]
                },
            }
        )

    def _mcp(self, tool: str, arguments: dict[str, Any]) -> None:
        call_id = f"toolu_{next(_ids)}"
        name = f"mcp__majordome__{tool}"
        self._message(
            self.model, [{"type": "tool_use", "id": call_id, "name": name, "input": arguments}]
        )
        assert self.mcp is not None
        text, failed = self.mcp.tool(tool, arguments)
        _log({"mcp_call": tool, "result": text, "error": failed})
        _emit(
            {
                "type": "user",
                "message": {
                    "content": [
                        {
                            "type": "tool_result",
                            "tool_use_id": call_id,
                            "content": text,
                            "is_error": failed,
                        }
                    ]
                },
            }
        )


if __name__ == "__main__":
    FakeClaude(sys.argv[1:]).run()
