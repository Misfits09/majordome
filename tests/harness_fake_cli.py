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
"""

from __future__ import annotations

import itertools
import json
import os
import queue
import subprocess
import sys
import threading
from typing import Any

READ_ONLY = {"Read", "Glob", "Grep", "LS", "TodoWrite", "WebFetch", "WebSearch"}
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
                "small_model": os.environ.get("ANTHROPIC_DEFAULT_HAIKU_MODEL"),
            }
        )
        config_path = _arg(self.argv, "--mcp-config")
        if config_path:
            with open(_local(config_path), encoding="utf-8") as handle:
                server = json.load(handle)["mcpServers"]["majordome"]
            self.mcp = McpClient(server["command"], server["args"])
            _log({"mcp_tools": self.mcp.tools})
        threading.Thread(target=self._read_stdin, daemon=True).start()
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
            message = self.inbox.get()
            if message.get("type") == "eof":
                return
            if message.get("type") == "control_request":
                self._control(message)
            elif message.get("type") == "user":
                _log({"user": message["message"]["content"]})
                self._turn()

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
                self.steered = True
                return False
            if not block:
                continue
            return False

    def _turn(self) -> None:
        turns = self.script.get("turns", [])
        steps = turns[self.turn_index] if self.turn_index < len(turns) else [{"answer": "ok"}]
        self.turn_index += 1
        answer = ""
        for step in steps:
            if "wait_for_steer" in step:
                if not self.steered and self._pending_interrupt(block=True):
                    return self._interrupted()
                continue
            if self.inbox.qsize() and self._pending_interrupt():
                return self._interrupted()
            if "say" in step:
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
                "terminal_reason": "aborted_streaming",
                "result": "",
            }
        )

    def _message(self, model: str, content: list[dict[str, Any]]) -> str:
        message_id = f"msg_{next(_ids)}"
        usage = {
            "input_tokens": 3,
            "output_tokens": 4,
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
            "output_tokens": 4,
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

    def _tool(self, name: str, arguments: dict[str, Any], result: str) -> None:
        call_id = f"toolu_{next(_ids)}"
        self._message(
            self.model, [{"type": "tool_use", "id": call_id, "name": name, "input": arguments}]
        )
        allowed, reason = True, ""
        if self.mcp is not None and self.permission_tool and name not in READ_ONLY:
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
