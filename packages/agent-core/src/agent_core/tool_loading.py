"""Which tools a request carries, and which the agent loads when it needs them.

Requests carry every platform tool the agent may use: they are the same at each step, so they are
read from the provider's cache, while one definition added in the middle of a session changes what
comes before the whole conversation and has all of it read again. MCP tools are too many for that
(a server can bring a hundred): each is deferred unless the agent keeps it active. Its name is
listed (grouped by server, in the cacheable part of the system prompt) and ``load_tools`` adds its
definition for the rest of the session. On a small window the platform's tools would leave no room
for the conversation: there, those outside the core set are deferred like MCP tools.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Sequence
from dataclasses import replace
from fnmatch import fnmatchcase

from llm_gateway.tokens import request_tokens

from specifications.interfaces.agent import CORE_TOOLS, ToolLoading
from specifications.interfaces.llm import ToolDefinition

# How the agent finds and loads a deferred tool, and reads how to use its server.
ALWAYS_LOADED = frozenset({"load_tools", "search_tools", "load_guidance"})
# The tools a platform gate sends the agent to when it refuses a call: an unknown or deferred tool
# (`search_tools`, `load_tools`), an MCP tool whose server has guidance (`load_guidance`), a
# change in plan mode (`exit_plan_mode`), a mission's result (`deliver`, which its request asks
# for: only on a mission run, through its toolset). No agent tool list, Slack allowlist or channel profile
# can take them away, or the refusal would be a dead end; a list written before one existed made
# every MCP tool with guidance unusable. Each is still offered only when it has work to do, and
# the platform itself denies one when it has none (`load_guidance` without guidance). Tools that
# merely improve a session (the checklist, skills) are not here: an administrator may leave them
# out of a narrow agent on purpose.
ESSENTIAL_TOOLS = ALWAYS_LOADED | frozenset({"exit_plan_mode", "deliver"})
MCP_PREFIX = "mcp__"
# The share of the window the platform's definitions may take; past it only the core ones are sent.
PLATFORM_TOOLS_SHARE = 0.25


def with_companions(listed: Iterable[str]) -> frozenset[str]:
    """A tool list with what its tools cannot work without.

    A shell clones a private repository only once ``clone_repository`` opened it, and the
    refusal says to call it, so a list that grants the shell grants that tool too. Not an
    essential tool: a blocklist can still take it away.
    """
    names = frozenset(listed)
    return names | {"clone_repository"} if "bash_exec" in names else names


def loading_for_window(
    loading: ToolLoading, allowed: Sequence[ToolDefinition], model: str, window_tokens: int
) -> ToolLoading:
    """``loading`` as a model with this window can afford it."""
    if loading.send_all:
        return loading
    platform = [d for d in allowed if not d.name.startswith(MCP_PREFIX)]
    size = request_tokens(model, (), platform)
    return replace(loading, core_only=size > window_tokens * PLATFORM_TOOLS_SHARE)


def is_sent(name: str, loading: ToolLoading) -> bool:
    """Whether every request carries ``name`` when the agent may use it: a platform tool (a core
    one when the window is small), or one the agent keeps active (names or patterns)."""
    if any(fnmatchcase(name, pattern) for pattern in loading.active):
        return True
    if name.startswith(MCP_PREFIX):
        return False
    return not loading.core_only or name in CORE_TOOLS or name in ALWAYS_LOADED


def deferred_names(
    definitions: Sequence[ToolDefinition],
    loading: ToolLoading,
    enabled_for_turn: Callable[[str], bool] = lambda _name: False,
) -> frozenset[str]:
    """The tools of ``definitions`` the agent must load before their definition is sent.

    The allowed MCP tools (and on a small window the platform's tools outside the core), except
    those the agent keeps active and those switched on for this turn by its session or transport
    (``enabled_for_turn``).
    """
    if loading.send_all:
        return frozenset()
    return frozenset(
        d.name for d in definitions if not is_sent(d.name, loading) and not enabled_for_turn(d.name)
    )


def server_of(name: str) -> str:
    """``mcp__<server>__<tool>`` -> ``<server>``; anything else is the platform's own."""
    if name.startswith(MCP_PREFIX):
        rest = name[len(MCP_PREFIX) :]
        return rest.split("__", 1)[0] if "__" in rest else rest
    return "platform"


# A server with more tools than this is listed by short names, under its common prefix.
COMPACT_SERVER_FROM = 8


def resolve_tool_name(name: str, known: Iterable[str]) -> str:
    """``name`` as the registry knows it: an MCP tool's ``mcp__<server>__`` prefix may be left out.

    Only when exactly one tool ends with it; anything else is returned unchanged for the caller
    to report as unknown.
    """
    names = set(known)
    if name in names:
        return name
    matches = [n for n in names if n.startswith(MCP_PREFIX) and n.endswith(f"__{name}")]
    return matches[0] if len(matches) == 1 else name


def catalogue(names: Iterable[str]) -> str:
    """The deferred tools by name, one line per server, for the system prompt.

    A large server is listed under its shared prefix (``mcp__<server>__``), which each name would
    otherwise repeat; ``load_tools`` accepts the short form.
    """
    by_server: dict[str, list[str]] = {}
    for name in sorted(names):
        by_server.setdefault(server_of(name), []).append(name)
    if not by_server:
        return ""
    lines = [
        "\n[Tools to load before use]",
        "- These tools exist but their definitions are not loaded. Call `load_tools` with the "
        "names you need (several at once), then call them; they stay loaded for the rest of "
        "the session. `search_tools` searches their descriptions.",
    ]
    for server, tools in sorted(by_server.items()):
        if server != "platform" and len(tools) > COMPACT_SERVER_FROM:
            prefix = f"{MCP_PREFIX}{server}__"
            short = ", ".join(t.removeprefix(prefix) for t in tools)
            lines.append(f"  - {server} ({len(tools)}, names are `{prefix}<name>`): {short}")
        else:
            lines.append(f"  - {server} ({len(tools)}): " + ", ".join(tools))
    return "\n".join(lines)


# Tools that were removed under one name and live on under another: an agent's tool list saved
# with the old name keeps the tool.
RENAMED_TOOLS: dict[str, str] = {
    "task_start": "process_start",
    "task_list": "process_list",
    "task_status": "process_output",
    "task_kill": "process_stop",
}


def current_tool_names(names: list[str]) -> list[str]:
    """``names`` with renamed tools under their current name, each once, in order."""
    return list(dict.fromkeys(RENAMED_TOOLS.get(name, name) for name in names))
