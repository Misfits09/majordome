"""The calls of one step: reads run beside each other, everything else in the order given."""

from __future__ import annotations

import asyncio
from typing import Any

from agent_core.context import ExecutionContext, current_execution_ctx
from agent_core.dispatcher import ToolDispatcher
from agent_core.tool_loading import ESSENTIAL_TOOLS
from agent_core.tools.registry import ToolRegistry
from sandbox_driver.fake_driver import FakeSandboxDriver
from turn_harness import run_turn

from specifications.interfaces.llm import ChatMessage
from tests.support.sandbox import running


class _SlowFiles(FakeSandboxDriver):
    """Writes take a while, and ``read_file`` waits for a second reader when told to."""

    def __init__(self, readers: int = 0) -> None:
        super().__init__()
        self.log: list[str] = []
        self.barrier = asyncio.Barrier(readers) if readers else None

    async def write_file(self, session_id: str, path: str, content: str, *a: Any, **k: Any) -> None:
        await asyncio.sleep(0.05)
        await super().write_file(session_id, path, content, *a, **k)
        self.log.append(f"wrote {path}")

    async def read_file(self, session_id: str, path: str, *a: Any, **k: Any) -> str:
        if self.barrier is not None:
            await asyncio.wait_for(self.barrier.wait(), 2)
        content = await super().read_file(session_id, path, *a, **k)
        await asyncio.sleep(0.02)
        self.log.append(f"read {path}")
        return content

    async def exec_command(self, session_id: str, command: str, *a: Any, **k: Any) -> Any:
        if command == "pytest -q":
            self.log.append("tests started")
        return await super().exec_command(session_id, command, *a, **k)


async def test_a_command_sent_with_a_write_runs_after_it() -> None:
    driver = running(_SlowFiles(), "session_order_reads", "s")
    calls = [
        ("file_write", {"path": "a.py", "content": "new"}),
        ("bash_exec", {"command": "pytest -q"}),
    ]
    await run_turn("order_write_then_test", steps=[("calls", calls)], driver=driver)

    assert driver.log.index("wrote /workspace/a.py") < driver.log.index("tests started")


async def test_reads_of_one_step_run_beside_each_other() -> None:
    driver = running(_SlowFiles(readers=2), "session_order_reads", "s")
    for name in ("a.py", "b.py"):
        await FakeSandboxDriver.write_file(driver, "session_order_reads", name, "x")
    calls = [("file_read", {"path": "a.py"}), ("file_read", {"path": "b.py"})]
    outcome = await run_turn("order_reads", steps=[("calls", calls)], driver=driver)

    results = [m for m in outcome.model.requests[1].messages if m.role == "tool"]
    assert len(results) == 2 and not any("failed" in (m.content or "") for m in results)


async def test_two_spellings_of_one_file_do_not_lose_an_edit() -> None:
    """Parallel subagents in one tree edit beside each other: the lock is on the file."""
    driver = running(_SlowFiles(), "session_order_reads", "s")
    await FakeSandboxDriver.write_file(driver, "s", "/workspace/a.py", "one\ntwo\n")
    registry = ToolRegistry(driver=driver, session_id="s")
    dispatcher = ToolDispatcher(registry)

    def edit(path: str, old: str, new: str) -> Any:
        args = {"path": path, "target_block": old, "replacement_block": new}
        return dispatcher.run_guarded("s", "file_edit", args)

    await asyncio.gather(edit("a.py", "one", "ONE"), edit("/workspace/a.py", "two", "TWO"))

    assert await FakeSandboxDriver.read_file(driver, "s", "/workspace/a.py") == "ONE\nTWO\n"


class _Snapshots(FakeSandboxDriver):
    def __init__(self) -> None:
        super().__init__()
        self.log: list[str] = []

    async def exec_command(self, session_id: str, command: str, *a: Any, **k: Any) -> Any:
        if command.startswith("echo change"):
            self.log.append("change")
        return await super().exec_command(session_id, command, *a, **k)


async def test_changes_made_side_by_side_share_one_snapshot_taken_first(
    monkeypatch: Any,
) -> None:
    driver = running(_Snapshots(), "s")

    async def repositories(*_: Any) -> list[str]:
        return ["/workspace/repo"]

    async def snapshot(*_: Any) -> None:
        await asyncio.sleep(0.05)
        driver.log.append("snapshot")

    monkeypatch.setattr("agent_core.tools.registry.list_repositories", repositories)
    monkeypatch.setattr("agent_core.tools.git_tools.checkpoint_message", snapshot)
    registry = ToolRegistry(driver=driver, session_id="s")
    token = current_execution_ctx.set(
        ExecutionContext(session_id="s", event_queue=asyncio.Queue(), parent_model="m")
    )
    try:
        await asyncio.gather(
            registry.call_tool("bash_exec", {"command": "echo change 1"}),
            registry.call_tool("bash_exec", {"command": "echo change 2"}),
        )
    finally:
        current_execution_ctx.reset(token)

    assert driver.log == ["snapshot", "change", "change"]


async def test_an_interrupted_batch_still_answers_every_call() -> None:
    driver = running(_SlowFiles(), "session_order_reads", "s")
    dispatcher = ToolDispatcher(ToolRegistry(driver=driver, session_id="s"))
    messages: list[ChatMessage] = []
    calls = {
        i: {"id": f"c{i}", "name": "file_write", "arguments": f'{{"path":"{i}","content":""}}'}
        for i in range(3)
    }
    task = asyncio.create_task(dispatcher.execute_tool_calls("s", calls, asyncio.Queue(), messages))
    await asyncio.sleep(0.07)
    task.cancel()
    await asyncio.wait({task})

    assert [m.tool_call_id for m in messages if m.role == "tool"] == ["c0", "c1", "c2"]
    assert len(driver.log) == 1


async def test_plan_mode_allows_every_tool_a_refusal_points_to_and_every_read() -> None:
    registry = ToolRegistry(driver=running(FakeSandboxDriver(), "s"), session_id="s")
    context = ExecutionContext(session_id="s", event_queue=asyncio.Queue(), parent_model="m")
    context.plan_mode = True
    token = current_execution_ctx.set(context)
    try:
        for name in ESSENTIAL_TOOLS | {"process_output", "env_list", "delegate_subagent"}:
            assert not registry._plan_mode_blocked(name, {}), name
        assert registry._plan_mode_blocked("remember", {})
        assert registry._plan_mode_blocked("file_write", {"path": "a"})
    finally:
        current_execution_ctx.reset(token)
