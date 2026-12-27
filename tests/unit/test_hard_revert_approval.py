"""A hard revert waits for a person once, and not at all where critical calls are skipped."""

from __future__ import annotations

import asyncio
import pathlib

import pytest
from agent_core.context import ExecutionContext, TurnCallbacks, current_execution_ctx
from agent_core.tools.registry import ToolRegistry

from specifications.interfaces.agent import TurnPolicy
from tests.support.local_git_driver import LocalShellDriver


@pytest.mark.parametrize(
    ("mode", "cards"), [("ask", 1), ("auto_edit", 1), ("auto", 1), ("bypass", 0)]
)
async def test_a_hard_revert_asks_once(tmp_path: pathlib.Path, mode: str, cards: int) -> None:
    asked: list[str] = []

    async def approve(action_type: str, *args: object, **kwargs: object) -> str:
        asked.append(action_type)
        return "Denied by user"

    root = tmp_path / "ws"
    root.mkdir()
    registry = ToolRegistry(driver=LocalShellDriver(root, tmp_path / "shim"), session_id="s")  # type: ignore[arg-type]
    context = ExecutionContext(
        session_id="s",
        event_queue=asyncio.Queue(),
        parent_model="m",
        callbacks=TurnCallbacks(approval=approve),
        policy=TurnPolicy(permission_mode=mode),
    )
    token = current_execution_ctx.set(context)
    try:
        await registry.call_tool("git_revert", {"reference": "HEAD", "mode": "hard"})
    finally:
        current_execution_ctx.reset(token)

    assert len(asked) == cards, asked
