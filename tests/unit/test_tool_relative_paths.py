"""A relative path means the same folder to every tool."""

from __future__ import annotations

import asyncio
import shlex
from typing import Any

import pytest
from agent_core.context import ExecutionContext, TurnCallbacks, current_execution_ctx
from agent_core.tools.registry import ToolRegistry
from sandbox_driver.fake_driver import FakeSandboxDriver

from specifications.interfaces.sandbox import ExecResult
from tests.support.sandbox import running

ACTIVE = "/workspace/api"
FOLDERS = {ACTIVE, f"{ACTIVE}/src", "/workspace/web"}
EXISTING = FOLDERS | {"/workspace/web/notes.md", "/etc/passwd"}


class Workspace(FakeSandboxDriver):
    """Two repositories; records the folder every command ran in."""

    def __init__(self) -> None:
        super().__init__()
        running(self, "s_paths")
        self.ran_in: list[str] = []
        self.used: list[str] = []

    async def exec_command(
        self, session_id: str, command: str, workdir: str = "/workspace", **kwargs: Any
    ) -> ExecResult:
        await super().exec_command(session_id, "true")
        words = shlex.split(command)
        if words[0] == "test":
            return ExecResult(0 if words[2] in EXISTING else 1, "", "", 1)
        if words[0] == "git" and "rev-parse" in words:
            # Any folder of the two repositories is inside one.
            found = words[2] in FOLDERS
            return ExecResult(0 if found else 128, "", "", 1)
        self.ran_in.append(workdir)
        self.used.append(command)
        return ExecResult(0, "ok", "", 1)

    async def read_file(self, session_id: str, path: str) -> str:
        self.used.append(path)
        if path != "/workspace/web/notes.md":
            raise FileNotFoundError(path)
        return "todo"


@pytest.mark.parametrize(
    ("given", "meant"),
    [
        ("", ACTIVE),
        ("src", f"{ACTIVE}/src"),
        ("web", "/workspace/web"),
        ("/workspace/web", "/workspace/web"),
    ],
)
@pytest.mark.parametrize(
    ("tool", "parameter", "arguments"),
    [
        ("bash_exec", "cwd", {"command": "make"}),
        ("process_start", "workdir", {"command": "npm run dev"}),
        ("run_tests", "path", {"command": "pytest"}),
        ("git_status", "path", {}),
    ],
)
async def test_every_tool_resolves_a_folder_alike(
    tool: str, parameter: str, arguments: dict[str, Any], given: str, meant: str
) -> None:
    driver, prepared = Workspace(), []

    async def prepare(session_id: str, folder: str) -> None:
        prepared.append(folder)

    registry = ToolRegistry(driver=driver, session_id="s_paths")
    context = ExecutionContext(
        session_id="s_paths",
        event_queue=asyncio.Queue(),
        parent_model="m",
        active_repository=ACTIVE,
        callbacks=TurnCallbacks(prepare_folder=prepare),
    )
    token = current_execution_ctx.set(context)
    try:
        shown = await registry.call_tool(tool, {**arguments, parameter: given})
    finally:
        current_execution_ctx.reset(token)

    # The organization's setup is prepared where the command then runs.
    assert prepared == ([] if tool == "git_status" else [meant])
    assert meant in driver.ran_in, shown
    wrong = FOLDERS - {meant, ACTIVE}
    assert not wrong & set(driver.ran_in), shown


@pytest.mark.parametrize(
    ("tool", "arguments"),
    [
        ("file_read", {"path": "web/notes.md"}),
        ("list_dir", {"path": "web"}),
        ("glob_files", {"pattern": "*.md", "path": "web"}),
        ("grep_search", {"pattern": "todo", "path": "web"}),
    ],
)
async def test_a_reading_tool_finds_what_only_exists_under_the_workspace(
    tool: str, arguments: dict[str, Any]
) -> None:
    driver = Workspace()
    registry = ToolRegistry(driver=driver, session_id="s_paths")
    context = ExecutionContext(
        session_id="s_paths",
        event_queue=asyncio.Queue(),
        parent_model="m",
        active_repository=ACTIVE,
    )
    token = current_execution_ctx.set(context)
    try:
        await registry.call_tool(tool, arguments)
    finally:
        current_execution_ctx.reset(token)

    used = " ".join(driver.used)
    assert "/workspace/web" in used
    assert f"{ACTIVE}/web" not in used


async def test_the_fallback_never_leads_a_read_out_of_the_workspace() -> None:
    driver = Workspace()
    registry = ToolRegistry(driver=driver, session_id="s_paths")
    context = ExecutionContext(
        session_id="s_paths",
        event_queue=asyncio.Queue(),
        parent_model="m",
        active_repository=ACTIVE,
    )
    token = current_execution_ctx.set(context)
    try:
        await registry.call_tool("file_read", {"path": "../etc/passwd"})
    finally:
        current_execution_ctx.reset(token)

    read = " ".join(driver.used)
    assert "p=/workspace/etc/passwd;" in read and "p=/etc/passwd;" not in read
