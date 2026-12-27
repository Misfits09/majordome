"""The order the calls of one step run in.

A model sends an edit together with the test of it, or an approval request together with what
needs approving. Run all at once, the test reads the old file and the change does not wait. So
calls that only read, and delegations, run beside each other; every other call runs alone, after
all the calls before it and before all the calls after it.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable, Sequence
from typing import Any

from agent_core.tools.registry import ToolRegistry

# Classed as reads (they change no file and need no approval), but what a later call finds
# depends on them: where it runs, what it may do, what a person decided, what has finished.
ORDERED_READS: frozenset[str] = frozenset(
    {
        "ask_question",
        "clone_repository",
        "create_artifact",
        "deliver",
        "enter_plan_mode",
        "exit_plan_mode",
        "git_checkpoint",
        "github_unwatch",
        "github_watch",
        "load_guidance",
        "load_tools",
        "process_wait",
        "propose_change",
        "forget",
        "remember",
        "request_approval",
        "session_rename",
        "set_active_repository",
        "subagent_cancel",
        "update_artifact",
        "update_task_checklist",
        "wait_for",
    }
)


def _runs_beside_others(registry: ToolRegistry, call: dict[str, Any]) -> bool:
    name = str(call.get("name") or "")
    if name in ORDERED_READS:
        return False
    raw = call.get("arguments")
    try:
        arguments = json.loads(raw) if isinstance(raw, str) else raw
    except ValueError:
        arguments = None
    return registry.only_reads(name, arguments if isinstance(arguments, dict) else {})


def batches(registry: ToolRegistry, calls: Sequence[dict[str, Any]]) -> list[list[dict[str, Any]]]:
    """``calls`` in the order given, neighbours that may run together grouped."""
    grouped: list[list[dict[str, Any]]] = []
    open_group = False
    for call in calls:
        beside = _runs_beside_others(registry, call)
        if beside and open_group:
            grouped[-1].append(call)
        else:
            grouped.append([call])
        open_group = beside
    return grouped


async def run_in_order[T](
    registry: ToolRegistry,
    calls: Sequence[dict[str, Any]],
    execute: Callable[[dict[str, Any]], Awaitable[T]],
) -> list[T]:
    """Run ``execute`` on each call, batch after batch; the results in the calls' order."""
    results: list[T] = []
    for batch in batches(registry, calls):
        results.extend(await asyncio.gather(*(execute(call) for call in batch)))
    return results
