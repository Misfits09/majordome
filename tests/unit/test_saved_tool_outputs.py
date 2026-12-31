"""What is kept of a tool's output, and what a model reads of it."""

from __future__ import annotations

import asyncio
import json
import re
from typing import Any

import pytest
from agent_core.context import ExecutionContext, current_execution_ctx
from agent_core.dispatcher import ToolDispatcher
from agent_core.tools.builtin import workspace
from agent_core.tools.offload import offload_tool_output, read_offloaded
from agent_core.tools.registry import ToolRegistry
from sandbox_driver.fake_driver import FakeSandboxDriver

from specifications.interfaces.sandbox import ExecResult
from tests.support.sandbox import running

SAVED = re.compile(r"saved to (/workspace/\.majordome/outputs/\S+?\.txt)")


class PrintingDriver(FakeSandboxDriver):
    """Every command prints ``text``."""

    def __init__(self, text: str) -> None:
        super().__init__()
        self.text = text

    async def exec_command(self, session_id: str, command: str, **kwargs: Any) -> ExecResult:
        await super().exec_command(session_id, "true")
        return ExecResult(0, self.text, "", 1)


async def _call(registry: ToolRegistry, session_id: str, name: str, args: dict[str, Any]) -> str:
    queue: asyncio.Queue[Any] = asyncio.Queue()
    token = current_execution_ctx.set(
        ExecutionContext(session_id=session_id, event_queue=queue, parent_model="m")
    )
    try:
        call = {"id": "call_1", "name": name, "arguments": json.dumps(args)}
        _, _, output, _ = await ToolDispatcher(registry).execute_single_tool(
            session_id, call, queue
        )
        return output
    finally:
        current_execution_ctx.reset(token)


@pytest.mark.parametrize("lines", [3_000, 150])
async def test_a_long_command_output_is_saved_whole(lines: int) -> None:
    # 3,000 lines are cut by the shell tool itself; 150 wide ones only by their bytes.
    width = 20 if lines > 400 else 400
    text = "\n".join(f"line {n:05d} {'x' * width}" for n in range(1, lines + 1))
    session = f"s_whole_{lines}"
    driver = running(PrintingDriver(text), session)
    registry = ToolRegistry(driver=driver, session_id=session)

    shown = await _call(registry, session, "bash_exec", {"command": "make"})

    found = SAVED.search(shown)
    assert found, shown
    saved = await read_offloaded(session, found[1], None)
    assert saved == text
    if lines == 3_000:
        assert "of 3,000 omitted" in shown
    assert len(shown) < 13_000


async def test_repeated_and_endless_call_ids_each_read_back_their_own_output() -> None:
    first, second, third = ("\n".join(f"{tag} {n}" for n in range(900)) for tag in "abc")
    long_id = "call_" + "s" * 2_000

    shown = [
        await offload_tool_output(text, "s_ids", call_id, threshold=600)
        for text, call_id in ((first, "bash:0"), (second, "bash:0"), (third, long_id))
    ]

    for excerpt, text in zip(shown, (first, second, third), strict=True):
        found = SAVED.search(excerpt)
        assert found and len(found[1]) < 100
        assert await read_offloaded("s_ids", found[1], None) == text


async def test_what_repo_foreach_leaves_out_of_each_repository_is_saved(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def five(*_: Any) -> list[str]:
        return [f"/workspace/repo{n}" for n in range(5)]

    monkeypatch.setattr(workspace, "list_repositories", five)
    text = "\n".join(f"line {n:05d} {'x' * 200}" for n in range(1, 201))
    session = "s_foreach"
    driver = running(PrintingDriver(text), session)
    registry = ToolRegistry(driver=driver, session_id=session)

    shown = await _call(registry, session, "repo_foreach", {"command": "make"})

    found = SAVED.search(shown)
    assert found, shown
    saved = await read_offloaded(session, found[1], None)
    assert saved is not None and saved.count("line 00100 ") == 5
    assert "lines omitted]" not in saved


def _api_response() -> str:
    items = [
        {"id": n, "schema": {"type": "string"}, "html_url": f"https://x.test/{n}", "next": None}
        for n in range(150)
    ]
    return json.dumps({"items": items, "names": [], "enabled": False}, separators=(",", ":"))


async def test_json_from_a_command_loses_no_field() -> None:
    text = _api_response()
    assert 6_000 < len(text) < 25_000

    shown = await offload_tool_output(text, "s_json", "c1", tool_name="bash_exec")

    found = SAVED.search(shown)
    saved = await read_offloaded("s_json", found[1], None) if found else shown
    assert saved == text or all(key in shown for key in ("schema", "html_url", "next: null"))
    assert "Left out" not in shown


async def test_pruned_ticket_json_says_what_was_left_out_and_where_the_rest_is() -> None:
    text = _api_response()

    shown = await offload_tool_output(text, "s_tickets", "c1", tool_name="mcp__jira__search")

    assert "Left out: html_url, names, null or empty fields, schema" in shown
    found = SAVED.search(shown)
    assert found and await read_offloaded("s_tickets", found[1], None) == text


@pytest.mark.parametrize(
    "content",
    ["y" * 1_000_000, "\n".join("w" * 1_800 for _ in range(2_000))],
    ids=["one-long-line", "many-wide-lines"],
)
@pytest.mark.parametrize("window", [{}, {"start_line": 1, "end_line": 100_000}])
async def test_reading_a_saved_output_stays_within_the_budget(
    content: str, window: dict[str, int]
) -> None:
    session = "s_read"
    shown = await offload_tool_output(content, session, "c1", tool_name="mcp__x__y")
    found = SAVED.search(shown)
    assert found, shown[:500]
    registry = ToolRegistry(driver=running(FakeSandboxDriver(), session), session_id=session)

    read = await _call(registry, session, "file_read", {"path": found[1], **window})

    assert len(read.encode()) < 25_300
    assert "call file_read with start_line=" in read
