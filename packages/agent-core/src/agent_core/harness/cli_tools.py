"""The CLIs' own tools, as the platform names and classifies them.

A harness CLI keeps its built-in tools (Claude Code's Bash, Edit, Read...; Codex's command and
file-change items). Each call is mapped onto the platform tool that does the same thing, so
that one name and argument shape drives both the gate (the session's permission mode, plan mode,
critical commands, remembered approvals) and the cockpit's rendering (a terminal block for a
command, a diff for an edit).
"""

from __future__ import annotations

import posixpath
import shlex
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from specifications.interfaces.harness import (
    HARNESS_APPROVAL_TOOL_FULL,
    HARNESS_MCP_SERVER,
    HARNESS_PLATFORM_TOOLS,
)

BRIDGE_PREFIX = f"mcp__{HARNESS_MCP_SERVER}__"
_SHELLS = frozenset({"bash", "sh", "zsh"})
_MCP_PREFIX = "mcp__"
_PLATFORM_NAMES = frozenset(HARNESS_PLATFORM_TOOLS)

# Claude Code tools that act on nothing the platform judges: planning, its own task list and
# subagents (whose tool calls are judged one by one), loading tools and skills.
CLAUDE_UNGATED_TOOLS: frozenset[str] = frozenset(
    {
        "Agent",
        "AskUserQuestion",
        "BashOutput",
        "DeferredToolPlaceholder",
        "EnterPlanMode",
        "ExitPlanMode",
        "ListMcpResourcesTool",
        "ReadMcpResourceTool",
        "ReportFindings",
        "Skill",
        "Task",
        "TaskCreate",
        "TaskGet",
        "TaskList",
        "TaskOutput",
        "TaskStop",
        "TaskUpdate",
        "TodoWrite",
        "ToolSearch",
    }
)
# Claude Code tools no harness turn has: they would start work (a turn of the CLI's own) later,
# reach other sessions on the machine, or ask a person past the platform.
CLAUDE_UNAVAILABLE_TOOLS: tuple[str, ...] = (
    "AskUserQuestion",
    "CronCreate",
    "CronDelete",
    "CronList",
    "ListAgents",
    "Monitor",
    "ScheduleWakeup",
    "SendMessage",
    "Workflow",
)
# What the CLI must ask about, even where it would not, when hooks or gated tools apply.
CLAUDE_ASKED_TOOLS: tuple[str, ...] = (
    "Bash",
    "Edit",
    "Glob",
    "Grep",
    "NotebookEdit",
    "Read",
    "WebFetch",
    "WebSearch",
    "Write",
)


@dataclass(frozen=True)
class PlatformCall:
    """A CLI tool call under the platform's name, with the arguments the platform expects."""

    name: str
    arguments: dict[str, Any]


def _path(arguments: Mapping[str, Any]) -> str:
    return str(
        arguments.get("file_path") or arguments.get("notebook_path") or arguments.get("path") or ""
    )


def claude_display(name: str, arguments: Mapping[str, Any]) -> PlatformCall:
    """How a Claude Code tool call is shown: the platform tool it matches, or itself."""
    args = dict(arguments)
    if name.startswith(BRIDGE_PREFIX):
        return PlatformCall(bridge_tool_name(name[len(BRIDGE_PREFIX) :]), args)
    mapped: dict[str, tuple[str, dict[str, Any]]] = {
        "Bash": ("bash_exec", {"command": args.get("command", "")}),
        "Read": ("file_read", {"path": _path(args)}),
        "NotebookRead": ("file_read", {"path": _path(args)}),
        "Write": ("file_write", {"path": _path(args), "content": args.get("content", "")}),
        "Edit": (
            "file_edit",
            {
                "path": _path(args),
                "old_string": args.get("old_string", ""),
                "new_string": args.get("new_string", ""),
            },
        ),
        "MultiEdit": ("file_edit", {"path": _path(args), "edits": args.get("edits", [])}),
        "NotebookEdit": ("file_edit", {"path": _path(args)}),
        "Grep": ("grep_search", {"pattern": args.get("pattern", ""), "path": args.get("path", "")}),
        "Glob": ("glob_files", {"pattern": args.get("pattern", ""), "path": args.get("path", "")}),
        "LS": ("list_dir", {"path": _path(args)}),
        "WebFetch": ("web_fetch", {"url": args.get("url", "")}),
        "WebSearch": ("web_search", {"query": args.get("query", "")}),
        "TodoWrite": ("update_task_checklist", {"tasks": args.get("todos", [])}),
        "Task": (
            "delegate_subagent",
            {"role": args.get("subagent_type", ""), "task": args.get("prompt", "")},
        ),
    }
    mapped["Agent"] = mapped["Task"]
    if name in mapped:
        platform_name, platform_args = mapped[name]
        return PlatformCall(platform_name, {**args, **platform_args})
    return PlatformCall(name, args)


def claude_gate(name: str, arguments: Mapping[str, Any]) -> PlatformCall | None:
    """The platform call a Claude Code permission request is judged as; ``None`` to allow it.

    Calls to the bridge are allowed here: the registry gates each one itself when it runs, so
    asking twice would show the person two cards for one action.
    """
    if name == HARNESS_APPROVAL_TOOL_FULL or name.startswith(BRIDGE_PREFIX):
        return None
    if name in CLAUDE_UNGATED_TOOLS:
        return None
    if name in ("KillShell", "KillBash"):
        return PlatformCall("process_stop", dict(arguments))
    shown = claude_display(name, arguments)
    if shown.name == name:
        # A tool the platform does not know (another MCP server the CLI found, a new built-in):
        # treated as a command, which the stricter modes gate.
        return PlatformCall(f"cli:{name}", dict(arguments))
    return shown


def codex_gate(kind: str, params: Mapping[str, Any]) -> PlatformCall:
    """The platform call a Codex approval request is judged as."""
    if kind == "command":
        return PlatformCall(
            "bash_exec",
            {"command": _unwrapped(params.get("command")), "cwd": params.get("cwd", "")},
        )
    if kind == "file_change":
        return PlatformCall(
            "apply_patch", {"changes": params.get("changes", params.get("fileChanges", {}))}
        )
    return PlatformCall(f"cli:{kind}", dict(params))


def _unwrapped(command: Any) -> str:
    """The command itself, without the ``bash -lc '…'`` Codex runs it through, so that a
    remembered rule and the critical-command list read what the agent asked for."""
    if isinstance(command, list):
        parts = [str(part) for part in command]
    else:
        try:
            parts = shlex.split(str(command or ""))
        except ValueError:
            return str(command)
    if len(parts) == 3 and posixpath.basename(parts[0]) in _SHELLS and parts[1] in ("-c", "-lc"):
        return parts[2]
    return " ".join(parts) if isinstance(command, list) else str(command or "")


def bridge_tool_name(exposed: str) -> str:
    """The platform name of a tool the bridge exposes as ``exposed``.

    Platform tools keep their names; an MCP server's ``mcp__<server>__<tool>`` is exposed as
    ``<server>__<tool>`` (the CLI adds its own ``mcp__majordome__`` prefix).
    """
    return (
        exposed if exposed in _PLATFORM_NAMES or "__" not in exposed else f"{_MCP_PREFIX}{exposed}"
    )


def exposed_tool_name(platform_name: str) -> str:
    """The name the bridge exposes a platform tool under (see ``bridge_tool_name``)."""
    return (
        platform_name[len(_MCP_PREFIX) :]
        if platform_name.startswith(_MCP_PREFIX)
        else platform_name
    )
