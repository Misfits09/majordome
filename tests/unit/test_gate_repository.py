"""An approval names the repository the call acts in, not merely the session's active one."""

from __future__ import annotations

import asyncio
import pathlib
import subprocess
from typing import Any

import pytest
from agent_core.context import ExecutionContext, TurnCallbacks, current_execution_ctx
from agent_core.tools.registry import ToolRegistry

from specifications.interfaces.agent import ApprovalDetails, TurnPolicy
from tests.support.local_git_driver import LocalShellDriver


def _clone(folder: pathlib.Path, origin: str) -> None:
    for command in (["init", "-q"], ["remote", "add", "origin", origin]):
        subprocess.run(["git", "-C", str(folder), *command], check=True)


@pytest.mark.parametrize(
    ("tool", "arguments", "named"),
    [
        ("git_push", {}, "acme/api"),
        ("git_push", {"path": "infra"}, "acme/infra"),
        ("git_commit", {"message": "m", "path": "/workspace/infra"}, "acme/infra"),
        ("git_open_pr", {"title": "t", "body": "b", "path": "infra"}, "acme/infra"),
        (
            "git_open_pr",
            {"title": "t", "body": "b", "target_repository": "Upstream/API"},
            "upstream/api",
        ),
        (
            "github_pull_request",
            {"repository": "https://github.com/other/repo", "actions": ["comment"], "number": 1},
            "other/repo",
        ),
        (
            "github_issues",
            {"repository": "other/repo", "action": "close", "number": 1},
            "other/repo",
        ),
        ("repo_foreach", {"command": "git push"}, ""),
    ],
)
async def test_an_approval_names_the_repository_the_call_acts_in(
    tmp_path: pathlib.Path, tool: str, arguments: dict[str, Any], named: str
) -> None:
    """It is what the person reads before approving, and what a remembered rule covers."""
    asked: list[ApprovalDetails] = []

    async def approve(*call: Any) -> str:
        asked.append(call[3])
        return "Denied by user"

    root = tmp_path / "ws"
    for name in ("api", "infra"):
        (root / name).mkdir(parents=True)
        _clone(root / name, f"https://github.com/acme/{name}.git")
    registry = ToolRegistry(driver=LocalShellDriver(root, tmp_path / "shim"), session_id="s")  # type: ignore[arg-type]
    context = ExecutionContext(
        session_id="s",
        event_queue=asyncio.Queue(),
        parent_model="m",
        callbacks=TurnCallbacks(approval=approve),
        policy=TurnPolicy(permission_mode="ask"),
    )
    context.active_repository = "api"
    token = current_execution_ctx.set(context)
    try:
        await registry.call_tool(tool, arguments)
    finally:
        current_execution_ctx.reset(token)

    assert [details.repository for details in asked] == [named]
