"""Delegates that can do their job: the right tools, the workspace, the main turn's limits."""

from __future__ import annotations

import asyncio
import dataclasses
import json
from collections.abc import AsyncIterator
from typing import Any

import pytest
from agent_core.context import ExecutionContext, current_execution_ctx
from agent_core.dispatcher import ToolDispatcher
from agent_core.orchestrator import AsyncReActOrchestrator
from agent_core.subagents import DEFAULT_SUBAGENT_CONFIGS, FINAL_REPORT_NOTE, SubagentRunner
from agent_core.tools.registry import ToolRegistry
from api.services.session_support import ACTIVE_REPOSITORY_KEY
from api.services.transcript import InMemoryTranscriptStore
from sandbox_driver.fake_driver import FakeSandboxDriver

from specifications.interfaces.agent import (
    SubagentConfig,
    SubagentTaskRequest,
)
from specifications.interfaces.llm import ModelRequest, StreamChunk, ToolDefinition
from specifications.interfaces.sandbox import ExecResult, WorkspaceSpec
from tests.support.sandbox import put_file, running
from tests.turn_harness import ScriptedModel, run_turn


def test_the_built_in_roles_can_search_and_test() -> None:
    searching = {"grep_search", "glob_files", "list_dir", "code_search", "file_read"}
    for role in ("researcher", "security_auditor"):
        assert searching <= set(DEFAULT_SUBAGENT_CONFIGS[role].whitelisted_tools)
    assert {"run_tests", "grep_search", "list_dir"} <= set(
        DEFAULT_SUBAGENT_CONFIGS["qa_verifier"].whitelisted_tools
    )
    assert all(config.max_turns == 40 for config in DEFAULT_SUBAGENT_CONFIGS.values())


async def test_a_delegate_searches_the_active_repository_and_reports() -> None:
    driver = FakeSandboxDriver()
    driver.script_command("rg ", ExecResult(0, "src/auth.py:3:def login():\n", "", 1))

    outcome = await run_turn(
        "org_delegate",
        script=[
            ("delegate_subagent", {"role": "researcher", "task": "Where is login defined?"}),
            ("grep_search", {"pattern": "def login"}),
        ],
        metadata={ACTIVE_REPOSITORY_KEY: "/workspace/api"},
        driver=driver,
    )

    subagent_request = outcome.model.requests[1]
    system = subagent_request.messages[0].content
    assert "The active repository is /workspace/api" in system
    assert "Your tools are read-only" in system
    searches = [c for _, c in driver.exec_calls if c.startswith("rg ") or " rg " in c]
    assert searches and "/workspace/api" in searches[0], "relative paths use the active repository"
    completed = [e for e in outcome.events if e.event_type == "subagent_completed"]
    assert completed and completed[0].payload["tool_calls_count"] == 1


async def test_a_delegate_reading_a_long_file_by_its_footers_misses_no_line() -> None:
    source = "".join(f"value_{n} = {n}\n" for n in range(1, 1001))
    driver = FakeSandboxDriver(seed_files={"src/long.py": source})
    read = {"path": "src/long.py", "line_numbers": False}

    outcome = await run_turn(
        "org_delegate_reads",
        script=[
            ("delegate_subagent", {"role": "researcher", "task": "Review src/long.py."}),
            ("file_read", read),
            ("file_read", {**read, "start_line": 401}),
            ("file_read", {**read, "start_line": 801}),
        ],
        driver=driver,
    )

    windows: dict[str, str] = {}
    for request in outcome.model.requests:
        for message in request.messages:
            if message.role == "tool" and "long.py: lines" in (message.content or ""):
                windows[str(message.tool_call_id)] = str(message.content)
    shown = [text.rsplit("\n[", 1) for text in windows.values()]
    assert [footer.split(": ")[1].split(";")[0] for _, footer in shown] == [
        "lines 1-400 of 1000",
        "lines 401-800 of 1000",
        "lines 801-1000 of 1000",
    ]
    assert "".join(body for body, _ in shown) == source


class _AlwaysCallsTools:
    """Keeps calling a tool while it may; writes a report when it may not."""

    def __init__(self) -> None:
        self.requests: list[ModelRequest] = []

    async def chat_stream(self, request: ModelRequest) -> AsyncIterator[StreamChunk]:
        self.requests.append(request)
        if not request.tools:
            yield StreamChunk(text_delta="Report: checked a and b; c is unverified.")
            return
        yield StreamChunk(
            text_delta="still looking",
            tool_call_delta={
                "index": 0,
                "id": f"c{len(self.requests)}",
                "function": {"name": "slow_tool", "arguments": "{}"},
            },
        )


class _SlowRegistry(ToolRegistry):
    async def call_tool(self, name: str, arguments: dict[str, Any]) -> str:
        await asyncio.sleep(5)
        return "never"


def _role(max_turns: int) -> dict[str, SubagentConfig]:
    return {
        "worker": SubagentConfig(
            id="worker", name="W", role_title="W", description="", system_prompt="Work.",
            max_turns=max_turns, whitelisted_tools=["slow_tool"],
        )
    }  # fmt: skip


async def test_a_delegate_that_runs_out_of_steps_still_reports() -> None:
    gateway = _AlwaysCallsTools()
    registry = _SlowRegistry()
    registry.get_tool_definitions = lambda: [  # type: ignore[method-assign]
        ToolDefinition("slow_tool", "", {"type": "object"})
    ]
    dispatcher = ToolDispatcher(registry=registry, tool_timeout_seconds=1)
    runner = SubagentRunner(gateway, registry, configs=_role(2), dispatcher=dispatcher)

    result = await runner.run(SubagentTaskRequest(role="worker", task="t"), session_id="s")

    assert result.summary == "Report: checked a and b; c is unverified."
    assert gateway.requests[-1].messages[-1].content == FINAL_REPORT_NOTE.format(reason="2 steps")
    tool_results = [m.content for m in gateway.requests[-1].messages if m.role == "tool"]
    assert tool_results == ["Tool execution timed out after 1s"] * 2, "the main turn's budget"


async def test_the_organizations_step_limit_is_what_the_delegate_gets() -> None:
    gateway = _AlwaysCallsTools()
    registry = _SlowRegistry()
    registry.call_tool = lambda name, arguments: asyncio.sleep(0, "ok")  # type: ignore[method-assign]
    registry.get_tool_definitions = lambda: [  # type: ignore[method-assign]
        ToolDefinition("slow_tool", "", {"type": "object"})
    ]

    await SubagentRunner(gateway, registry, configs=_role(3)).run(
        SubagentTaskRequest(role="worker", task="t"), session_id="s"
    )

    with_tools = [r for r in gateway.requests if r.tools]
    assert len(with_tools) == 3 and len(gateway.requests) == 4


def test_delegates_share_the_main_turns_dispatcher() -> None:
    orchestrator = AsyncReActOrchestrator(
        gateway=_AlwaysCallsTools(),  # type: ignore[arg-type]
        registry=ToolRegistry(),
        transcript_store=InMemoryTranscriptStore(),
    )

    assert orchestrator.subagent_runner.dispatcher is orchestrator.dispatcher


async def test_qa_verifier_runs_in_a_worktree_holding_the_parents_uncommitted_edits() -> None:
    driver = FakeSandboxDriver()
    driver.script_command("stash create", ExecResult(0, "stash_abc123\n", "", 1))
    driver.script_command("pytest", ExecResult(0, "1 passed in 0.1s\n", "", 1))

    await run_turn(
        "org_qa",
        script=[
            ("delegate_subagent", {"role": "qa_verifier", "task": "Run the tests"}),
            ("run_tests", {"path": "/workspace/repo"}),
        ],
        metadata={ACTIVE_REPOSITORY_KEY: "/workspace/repo"},
        driver=driver,
    )

    worktree_calls = [c for _, c in driver.exec_calls if "worktree add" in c]
    assert worktree_calls and "stash create" in worktree_calls[0], (
        "the verifier's tree starts from the parent's uncommitted edits"
    )


async def test_isolated_subagent_uses_stash_commit_and_surfaces_branch_in_report() -> None:
    driver = FakeSandboxDriver()
    driver.script_command("stash create", ExecResult(0, "stash_abc123\n", "", 1))
    driver.script_command("worktree add", ExecResult(0, "", "", 1))
    driver.script_command("commit", ExecResult(0, "", "", 1))
    driver.script_command("worktree remove", ExecResult(0, "", "", 1))
    driver.script_command("diff --name-only", ExecResult(0, "src/feature.py\n", "", 1))
    driver.script_command("diff --stat", ExecResult(0, " src/feature.py | 3 +++\n", "", 1))

    custom_coder = SubagentConfig(
        id="isolated_coder",
        name="Isolated Coder",
        role_title="Coder",
        description="Writes isolated code",
        system_prompt="You code.",
        whitelisted_tools=["file_write", "bash_exec"],
        isolation="worktree",
    )

    running(driver, "s_isolated")
    put_file(driver, "s_isolated", "repo/README.md", "a repository\n")
    registry = ToolRegistry(driver=driver)
    runner = SubagentRunner(
        gateway=_AlwaysCallsTools(),
        registry=registry,
        configs={"isolated_coder": custom_coder},
    )
    ctx = ExecutionContext(
        session_id="s_isolated",
        event_queue=asyncio.Queue(),
        parent_model="test-model",
        active_repository="/workspace/repo",
    )
    token = current_execution_ctx.set(ctx)
    try:
        res = await runner.run(
            SubagentTaskRequest(role="isolated_coder", task="Implement feature X"),
            session_id="s_isolated",
        )
    finally:
        current_execution_ctx.reset(token)

    # An isolated worktree must use git stash create to include dirty state
    worktree_adds = [c for _, c in driver.exec_calls if "worktree add" in c]
    assert worktree_adds, "an isolated writer must set up a worktree"
    assert "stash create" in worktree_adds[0], "stash create must capture uncommitted parent edits"
    assert res.branch and res.branch.startswith("subagent/sub_")
    assert res.changed_files == ["src/feature.py"], "changes come from git, not tool arguments"


@pytest.mark.parametrize("failing", ["start", "branch", "stopped"])
async def test_a_sandbox_of_its_own_that_cannot_be_used_leaves_no_copy(failing: str) -> None:
    """The parent's workspace is copied first: what fails after that must not keep the copy."""
    starting = asyncio.Event()

    class Driver(FakeSandboxDriver):
        async def start_sandbox(self, session_id: str) -> None:
            assert self.file_snapshot(session_id), "the copy is there"
            starting.set()
            if failing == "start":
                raise RuntimeError("exceeded quota")
            if failing == "stopped":
                await asyncio.sleep(60)
            await super().start_sandbox(session_id)

    driver = Driver()
    driver.script_command("subagent start", ExecResult(0, "", "", 1))
    driver.script_command("subagent base", ExecResult(128, "", "not a git repository", 1))
    parent = WorkspaceSpec("s_parent", "org", "user", container_image="img")
    await driver.ensure_workspace(parent)
    running(driver, "s_parent")
    put_file(driver, "s_parent", "repo/README.md", "a repository\n")

    async def spec_of(child_id: str) -> WorkspaceSpec:
        return dataclasses.replace(parent, session_id=child_id)

    ctx = ExecutionContext(
        session_id="s_parent",
        event_queue=asyncio.Queue(),
        parent_model="test-model",
        active_repository="/workspace/repo",
    )
    ctx.callbacks.subagent_sandbox_spec = spec_of
    config = dataclasses.replace(_role(2)["worker"], isolation="sandbox")
    runner = SubagentRunner(
        _AlwaysCallsTools(),  # type: ignore[arg-type]
        ToolRegistry(driver=driver),
        configs={"worker": config},
    )
    token = current_execution_ctx.set(ctx)
    try:
        delegated = asyncio.create_task(
            runner.run(SubagentTaskRequest(role="worker", task="t"), session_id="s_parent")
        )
        await asyncio.wait_for(starting.wait(), 5)
        if failing == "stopped":
            delegated.cancel()
            with pytest.raises(asyncio.CancelledError):
                await delegated
        else:
            assert (await delegated).status == "failed"
    finally:
        current_execution_ctx.reset(token)

    assert set(driver._files) == {"s_parent"}


class _EightReviewers(ScriptedModel):
    """The parent delegates eight reviews at once; every child reports twenty long findings."""

    async def chat_stream(self, request: ModelRequest) -> AsyncIterator[StreamChunk]:
        if any(tool.name == "report" for tool in request.tools or []):
            task = next(m.content for m in request.messages if m.role == "user")
            area = task[task.index("area-") :][:6]
            findings = [
                {"file": f"{area}/f{n}.py", "severity": "high", "evidence": "broken " * 80}
                for n in range(20)
            ]
            report = {"summary": f"Summary of {area}. " + "detail " * 600, "findings": findings}
            yield _call("report", report)
            return
        self.requests.append(request)
        if len(self.requests) == 1:
            asked = [{"role": "researcher", "task": f"Review area-{i}."} for i in range(8)]
            yield _call("delegate_subagents_parallel", {"delegations": asked})
            return
        yield StreamChunk(text_delta="Done.", is_finished=True)


def _call(name: str, arguments: dict[str, Any]) -> StreamChunk:
    function = {"name": name, "arguments": json.dumps(arguments)}
    return StreamChunk(
        tool_call_delta={"index": 0, "id": f"call_{name}", "function": function},
        is_finished=True,
        finish_reason="tool_calls",
    )


async def test_parallel_reviews_all_reach_the_parent() -> None:
    model = _EightReviewers()

    await run_turn("org_eight_reviews", model=model)

    read = [m.content for r in model.requests for m in r.messages if m.role == "tool"][-1]
    for i in range(8):
        assert f"Summary of area-{i}." in read
        assert f"area-{i}/f0.py" in read
    assert len(read) < 26_000
