"""The ``majordome`` MCP server a harness CLI calls: the platform's tools, served by the turn.

The CLI starts ``majordome-harness mcp`` as an ordinary stdio MCP server; the supervisor tunnels
its JSON-RPC here, so every call runs in the turn that is live: its execution context, tool
registry, gates, guidance, redaction and events. Nothing is reachable over the network and no
credential leaves the platform.

It also answers Claude Code's permission prompts (``--permission-prompt-tool``): each of the
CLI's own tool calls is judged as the platform tool it matches (``cli_tools``) and either
allowed, refused with a reason, or held for a person's decision like any gated call.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Awaitable, Callable
from typing import Any

from agent_core.context import current_execution_ctx
from agent_core.guidance import INLINE_GUIDANCE_CHARS
from agent_core.harness.cli_tools import (
    PlatformCall,
    bridge_tool_name,
    claude_gate,
    exposed_tool_name,
)
from agent_core.tool_loading import MCP_PREFIX, server_of
from agent_core.tools.clamp import clamp_output
from agent_core.tools.registry import ToolRegistry
from specifications.interfaces.harness import (
    HARNESS_APPROVAL_TOOL,
    HARNESS_MCP_SERVER,
    HARNESS_PLATFORM_TOOLS,
)
from specifications.interfaces.llm import ToolDefinition

logger = logging.getLogger(__name__)

PROTOCOL_VERSION = "2025-06-18"
# Results the CLI receives from a platform tool are clamped like the native loop's.
MAX_RESULT_BYTES = 48_000
# The plan a person is asked to approve when Claude Code leaves plan mode.
MAX_PLAN_CHARS = 20_000

# Runs a platform tool under the session's limits (the dispatcher's guarded path).
ToolRunner = Callable[[str, str, dict[str, Any]], Awaitable[str]]
# Judges one CLI tool call: ``None`` allows it, a string is the refusal the CLI gets.
CliGate = Callable[[PlatformCall], Awaitable[str | None]]

_APPROVAL_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "tool_name": {"type": "string"},
        "input": {"type": "object"},
        "tool_use_id": {"type": "string"},
    },
    "required": ["tool_name", "input"],
}


class McpBridge:
    """One MCP server instance per CLI connection (the CLI may reconnect)."""

    def __init__(
        self,
        registry: ToolRegistry,
        run_tool: ToolRunner,
        gate: CliGate,
        excluded: frozenset[str] = frozenset(),
    ) -> None:
        self._registry = registry
        self._run_tool = run_tool
        self._gate = gate
        # Tools that act on the session's sandbox, left out when the CLI runs elsewhere.
        self._excluded = excluded

    async def handle(self, raw: str) -> str | None:
        """Answer one JSON-RPC message; ``None`` for a notification."""
        try:
            message = json.loads(raw)
        except ValueError:
            return _error(None, -32700, "Parse error")
        if not isinstance(message, dict):
            return _error(None, -32600, "Invalid request")
        request_id = message.get("id")
        method = str(message.get("method") or "")
        if request_id is None:
            return None
        params = message.get("params") or {}
        try:
            result = await self._dispatch(method, params if isinstance(params, dict) else {})
        except _MethodNotFoundError:
            return _error(request_id, -32601, f"Method not found: {method}")
        except Exception as err:
            logger.warning("Harness bridge call %s failed: %s", method, err)
            return _error(request_id, -32603, f"Internal error: {err}")
        return json.dumps({"jsonrpc": "2.0", "id": request_id, "result": result})

    async def _dispatch(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        if method == "initialize":
            return {
                "protocolVersion": str(params.get("protocolVersion") or PROTOCOL_VERSION),
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": HARNESS_MCP_SERVER, "version": "1"},
            }
        if method == "ping":
            return {}
        if method == "tools/list":
            return {"tools": await self.tools()}
        if method == "tools/call":
            return await self._call(str(params.get("name") or ""), params.get("arguments") or {})
        raise _MethodNotFoundError(method)

    async def tools(self) -> list[dict[str, Any]]:
        """The tools this turn may use, as the CLI sees them."""
        definitions = self.platform_definitions()
        guided = await self._guidance_texts(definitions)
        listed = [
            {
                "name": exposed_tool_name(d.name),
                "description": _with_guidance(d.description, guided.get(server_of(d.name), "")),
                "inputSchema": d.parameters_json_schema or {"type": "object"},
            }
            for d in definitions
        ]
        listed.append(
            {
                "name": HARNESS_APPROVAL_TOOL,
                "description": "Decides whether a tool call may run (called by the CLI itself).",
                "inputSchema": _APPROVAL_SCHEMA,
            }
        )
        return listed

    def platform_definitions(self) -> list[ToolDefinition]:
        """Platform tools a CLI lacks, the turn's toolsets (Slack's) and the agent's MCP
        servers, as far as the turn allows them."""
        return [
            d
            for d in self._registry.get_tool_definitions()
            if (
                d.name in HARNESS_PLATFORM_TOOLS
                or self._registry.is_external(d.name)
                or self._registry.toolset_of(d.name) is not None
            )
            and d.name not in self._excluded
            and not self._registry.blocked_for_turn(d.name)
        ]

    async def _guidance_texts(self, definitions: list[ToolDefinition]) -> dict[str, str]:
        """Each listed server's guidance, put in effect so its tools may be called.

        A CLI has no ``load_guidance``: the guidance travels in the descriptions of the server's
        tools instead, which the CLI reads when it loads them.
        """
        ctx = current_execution_ctx.get()
        if ctx is None:
            return {}
        servers = {server_of(d.name) for d in definitions if d.name.startswith(MCP_PREFIX)}
        guided = {s: g for s in servers if (g := ctx.guidance_by_server.get(s)) is not None}
        if guided:
            await self._registry.put_guidance_in_effect(guided)
        return {server: guidance.text for server, guidance in guided.items()}

    async def _call(self, exposed: str, arguments: Any) -> dict[str, Any]:
        args = arguments if isinstance(arguments, dict) else {}
        if exposed == HARNESS_APPROVAL_TOOL:
            return _text(json.dumps(await self._approve(args)))
        name = bridge_tool_name(exposed)
        allowed = {d.name for d in self.platform_definitions()}
        if name not in allowed:
            return _text(f"Error: the tool '{exposed}' is not available in this turn.", error=True)
        ctx = current_execution_ctx.get()
        session_id = ctx.session_id if ctx is not None else ""
        try:
            output = await self._run_tool(session_id, name, args)
        except TimeoutError:
            return _text(f"Tool '{exposed}' timed out.", error=True)
        except Exception as err:
            return _text(f"Tool '{exposed}' failed: {err}", error=True)
        return _text(_redacted(clamp_output(output, max_bytes=MAX_RESULT_BYTES)))

    async def _approve(self, args: dict[str, Any]) -> dict[str, Any]:
        tool_input = args.get("input") if isinstance(args.get("input"), dict) else {}
        name = str(args.get("tool_name") or "")
        if name == "ExitPlanMode":
            refusal = await self._plan_refusal(str((tool_input or {}).get("plan") or ""))
        else:
            call = claude_gate(name, tool_input or {})
            refusal = await self._gate(call) if call is not None else None
        if refusal is None:
            return {"behavior": "allow", "updatedInput": tool_input}
        return {"behavior": "deny", "message": refusal}

    async def _plan_refusal(self, plan: str) -> str | None:
        """Claude Code asks to leave plan mode: the platform's plan approval answers."""
        ctx = current_execution_ctx.get()
        if ctx is None or not ctx.plan_mode:
            return None
        outcome = await self._run_tool(
            ctx.session_id, "exit_plan_mode", {"summary": plan[:MAX_PLAN_CHARS]}
        )
        return clamp_output(outcome, max_bytes=MAX_RESULT_BYTES) if ctx.plan_mode else None


class _MethodNotFoundError(Exception):
    pass


def _text(text: str, *, error: bool = False) -> dict[str, Any]:
    result: dict[str, Any] = {"content": [{"type": "text", "text": text}]}
    if error:
        result["isError"] = True
    return result


def _error(request_id: Any, code: int, message: str) -> str:
    return json.dumps(
        {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}}
    )


def _with_guidance(description: str, guidance: str) -> str:
    if not guidance:
        return description
    text = (
        guidance
        if len(guidance) <= INLINE_GUIDANCE_CHARS
        else guidance[:INLINE_GUIDANCE_CHARS] + "…"
    )
    return f"{description}\n\nHow this organization uses this server:\n{text}"


def _redacted(text: str) -> str:
    ctx = current_execution_ctx.get()
    redact = ctx.callbacks.redact_tool_output if ctx is not None else None
    if redact is None:
        return text
    result = redact(text)
    return result[0] if isinstance(result, tuple) else str(result)
