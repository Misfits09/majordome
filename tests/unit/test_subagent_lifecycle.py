"""What a subagent gives back and what bounds it: it outlives a tool's budget and permits, a cut
or failed child keeps what it had, its requests stay cacheable and fit, another organization
reaches none of it, and background children are bounded and can all be cancelled."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, replace
from typing import Any

import pytest
from agent_core.context import ExecutionContext, current_execution_ctx
from agent_core.dispatcher import ToolDispatcher
from agent_core.subagent_lanes import MAX_BACKGROUND_RUNNING
from agent_core.subagents import SubagentRunner
from agent_core.summarizer import FLATTENED_SUMMARY_SYSTEM
from agent_core.tools.registry import ToolRegistry
from api.services.subagent_runs import InMemorySubagentRunStore
from sandbox_driver.fake_driver import FakeSandboxDriver

from specifications.interfaces.agent import (
    AgentEvent,
    SubagentConfig,
    SubagentTaskRequest,
    TurnCallbacks,
    TurnPolicy,
)
from specifications.interfaces.llm import (
    CONTEXT_WINDOW_EXCEEDED,
    LLMGatewayProtocol,
    ModelRequest,
    StreamChunk,
)
from tests.turn_harness import ScriptedModel, run_turn


def is_child(request: Any) -> bool:
    return any((m.content or "").startswith("Delegated task:") for m in request.messages)


def call(name: str, arguments: str = "{}", call_id: str = "c1") -> StreamChunk:
    return StreamChunk(
        tool_call_delta={
            "index": 0,
            "id": call_id,
            "function": {"name": name, "arguments": arguments},
        }
    )


@dataclass
class SlowChild(ScriptedModel):
    """The turn follows its script; a child looks at a folder, takes its time and answers."""

    seconds: float = 0.0

    async def chat_stream(self, request: Any) -> AsyncIterator[StreamChunk]:
        if not is_child(request):
            async for chunk in super().chat_stream(request):
                yield chunk
            return
        self.requests.append(request)
        if not any(m.role == "tool" for m in request.messages):
            yield call("list_dir", '{"path": "/workspace"}')
            return
        await asyncio.sleep(self.seconds)
        yield StreamChunk(text_delta="The leak is in pool.py.", is_finished=True)


def told_to_the_parent(model: ScriptedModel) -> str:
    parent = [r for r in model.requests if not is_child(r) and r.tools]
    return "\n".join(m.content or "" for m in parent[-1].messages if m.role == "tool")


async def test_a_delegation_longer_than_the_tool_budget_reports(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("MAJORDOME_TOOL_TIMEOUT_SECONDS", "1")
    model = SlowChild(
        script=[("delegate_subagent", {"role": "researcher", "task": "Find the leak"})],
        seconds=1.5,
    )

    await run_turn("org_slow_child", model=model)

    assert "The leak is in pool.py." in told_to_the_parent(model)
    for request in (r for r in model.requests if is_child(r)):
        # The instructions and the history so far are read from the prompt cache next step.
        assert request.messages[0].cacheable and request.messages[-1].cacheable


async def test_more_delegations_than_permits_all_report(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MAJORDOME_TOOL_MAX_CONCURRENCY", "1")
    one = ("delegate_subagent", {"role": "researcher", "task": "Find the leak"})
    model = SlowChild(steps=[("calls", [one, one, one])])

    await asyncio.wait_for(run_turn("org_many_children", model=model), 60)

    assert told_to_the_parent(model).count("The leak is in pool.py.") == 3


async def test_a_plan_review_longer_than_the_tool_budget_still_reaches_the_person(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("MAJORDOME_TOOL_TIMEOUT_SECONDS", "1")
    registry = ToolRegistry(driver=FakeSandboxDriver(), session_id="s1")
    registry.bind_subagent_runner(runner_of(SlowChild(seconds=1.5)))
    cards: list[str] = []

    async def approve(action: str, summary: str, risk: str) -> str:
        cards.append(summary)
        return "Approved"

    registry.set_approval_callback(approve)
    ctx = replace(context(), policy=TurnPolicy(plan_critic=True))
    token = current_execution_ctx.set(ctx)
    try:
        await ToolDispatcher(registry).run_guarded("s1", "exit_plan_mode", {"summary": "Fix it"})
    finally:
        current_execution_ctx.reset(token)

    assert len(cards) == 1 and "The leak is in pool.py." in cards[0]


# --- the runner alone -----------------------------------------------------------------------------


class Gateway(LLMGatewayProtocol):
    """``reply(number, request)`` gives each request's chunks."""

    def __init__(self, reply: Callable[[int, ModelRequest], list[StreamChunk]]) -> None:
        self.reply = reply
        self.requests: list[ModelRequest] = []
        self.gate: asyncio.Event | None = None

    async def chat_stream(self, request: ModelRequest) -> AsyncIterator[StreamChunk]:
        self.requests.append(request)
        number = len(self.requests)
        if self.gate is not None:
            await self.gate.wait()
        for chunk in self.reply(number, request):
            yield chunk

    async def check_budget(self, tenant_org_id: str, tenant_user_id: str) -> bool:
        return True

    async def record_usage(self, *args: object, **kwargs: object) -> None:
        return None


def said(text: str) -> StreamChunk:
    return StreamChunk(text_delta=text, finish_reason="stop", is_finished=True)


async def until(true: Callable[[], bool]) -> None:
    async with asyncio.timeout(10):
        while not true():  # noqa: ASYNC110  (what is waited for sets no event)
            await asyncio.sleep(0.01)


def runner_of(gateway: Gateway, driver: FakeSandboxDriver | None = None) -> SubagentRunner:
    registry = ToolRegistry(driver=driver or FakeSandboxDriver(), session_id="s1")
    return SubagentRunner(gateway=gateway, registry=registry)


def context(org: str = "org_a", session: str = "s1", **callbacks: Any) -> ExecutionContext:
    return ExecutionContext(
        session_id=session,
        tenant_org_id=org,
        event_queue=asyncio.Queue(),
        parent_model="test-model",
        policy=TurnPolicy(permission_mode="auto"),
        callbacks=TurnCallbacks(**callbacks),
    )


@pytest.fixture
def in_a_turn() -> Any:
    token = current_execution_ctx.set(context())
    yield
    current_execution_ctx.reset(token)


RESEARCH = SubagentTaskRequest(role="researcher", task="Find the leak")


def unanswered(request: ModelRequest) -> set[str]:
    asked = {c["id"] for m in request.messages for c in (m.tool_calls or [])}
    return asked - {m.tool_call_id for m in request.messages if m.role == "tool"}


@pytest.mark.usefixtures("in_a_turn")
@pytest.mark.parametrize("report_fails", [False, True])
async def test_a_child_cut_by_its_wall_clock_pairs_its_calls_and_keeps_what_it_said(
    report_fails: bool,
) -> None:
    class SlowDisk(FakeSandboxDriver):
        async def exec_command(self, *args: Any, **kwargs: Any) -> Any:
            await asyncio.sleep(30)

    def reply(number: int, request: ModelRequest) -> list[StreamChunk]:
        if number == 1:
            return [StreamChunk(text_delta="The pool is never closed."), call("list_dir")]
        if report_fails:
            return [StreamChunk(error="provider down", is_finished=True)]
        return [said("Report: the pool.")]

    gateway = Gateway(reply)
    runner = runner_of(gateway, SlowDisk())
    runner.configs = {
        "researcher": replace(runner.configs["researcher"], max_wall_seconds=1),
    }

    result = await runner.run(RESEARCH, session_id="s1")

    assert result.status == "partial"
    assert len(gateway.requests) == 2 and unanswered(gateway.requests[-1]) == set()
    if report_fails:
        assert "The pool is never closed." in result.summary and "provider down" in result.summary
    else:
        assert result.summary == "Report: the pool."


@pytest.mark.usefixtures("in_a_turn")
async def test_a_model_error_keeps_what_the_child_had_found() -> None:
    def reply(number: int, request: ModelRequest) -> list[StreamChunk]:
        if number == 1:
            return [StreamChunk(text_delta="The pool is never closed."), call("list_dir")]
        return [StreamChunk(error="provider down", is_finished=True)]

    result = await runner_of(Gateway(reply)).run(RESEARCH, session_id="s1")

    assert result.status == "failed"
    assert "The pool is never closed." in result.summary and "provider down" in result.summary


@pytest.mark.usefixtures("in_a_turn")
@pytest.mark.parametrize("overflowing", [4, 5])
async def test_a_child_whose_request_does_not_fit_compacts_and_goes_on(overflowing: int) -> None:
    """Its fourth call is a step; its fifth, the report its step limit asks for."""
    calls: list[ModelRequest] = []

    def reply(number: int, request: ModelRequest) -> list[StreamChunk]:
        if request.tool_choice == "none" or request.messages[0].content == FLATTENED_SUMMARY_SYSTEM:
            return [said("## Objective\n- find the leak\n\n## Next Move\n1. report")]
        calls.append(request)
        if len(calls) == overflowing:
            error = StreamChunk(error="too long", finish_reason=CONTEXT_WINDOW_EXCEEDED)
            return [error]
        if len(calls) < 5:
            return [call("list_dir", f'{{"path": "/{number}"}}', f"c{number}")]
        return [said("The pool is never closed.")]

    runner = runner_of(Gateway(reply))
    if overflowing == 5:
        runner.configs = {"researcher": replace(runner.configs["researcher"], max_turns=4)}

    result = await runner.run(RESEARCH, session_id="s1")

    assert result.status == ("partial" if overflowing == 5 else "completed"), result.summary
    assert result.summary == "The pool is never closed."


async def test_another_organization_reaches_nothing_of_a_child_by_its_id() -> None:
    runs = InMemorySubagentRunStore()
    gateway = Gateway(lambda *_: [said("The secret is in vault.py.")])
    gateway.gate = asyncio.Event()
    runner = runner_of(gateway)
    token = current_execution_ctx.set(context(subagent_runs=runs))
    started = await runner.start_background(replace(RESEARCH, background=True), "s1")
    subagent_id = started.split("subagent ")[1].split()[0]
    runner.remember_branch(subagent_id, "/workspace/app", "researcher")
    current_execution_ctx.reset(token)

    async def as_another(act: Callable[[], Any]) -> Any:
        other = current_execution_ctx.set(context("org_b", subagent_runs=runs))
        try:
            return await act()
        finally:
            current_execution_ctx.reset(other)

    assert "no subagent" in await as_another(lambda: runner.cancel(subagent_id))
    assert await as_another(lambda: runner.is_active(subagent_id)) is False
    gateway.gate.set()
    token = current_execution_ctx.set(context(subagent_runs=runs))
    await until(lambda: not runner._background)
    assert "vault.py" in await runner.status(subagent_id)
    current_execution_ctx.reset(token)
    assert "vault.py" not in await as_another(lambda: runner.status(subagent_id))
    assert await as_another(lambda: runner.settled(subagent_id)) is None

    async def branch() -> Any:
        return runner.branch(subagent_id)

    assert await as_another(branch) is None


async def test_background_children_run_a_bounded_number_at_once_and_all_cancel() -> None:
    runs = InMemorySubagentRunStore()
    ended: list[AgentEvent] = []

    async def sink(event: AgentEvent) -> None:
        if event.event_type == "subagent_completed":
            ended.append(event)

    gateway = Gateway(lambda *_: [said("done")])
    gateway.gate = asyncio.Event()
    runner = runner_of(gateway)
    token = current_execution_ctx.set(context(subagent_runs=runs, subagent_event_sink=sink))
    total = MAX_BACKGROUND_RUNNING + 2
    answers = [
        await runner.start_background(replace(RESEARCH, background=True), "s1")
        for _ in range(total)
    ]
    await until(lambda: len(gateway.requests) >= MAX_BACKGROUND_RUNNING)
    await asyncio.sleep(0.05)

    assert len(gateway.requests) == MAX_BACKGROUND_RUNNING
    assert sum("It starts when" in answer for answer in answers) == 2
    active = await runs.list_active("org_a", "s1")
    assert [r.status for r in active].count("queued") == 2 and len(active) == total

    await runner.cancel_session("s1")

    assert await runs.list_active("org_a", "s1") == []
    assert len(ended) == total
    assert len(gateway.requests) == MAX_BACKGROUND_RUNNING, "none started as others were cancelled"
    current_execution_ctx.reset(token)


@pytest.mark.usefixtures("in_a_turn")
async def test_shared_tree_writers_run_one_at_a_time_in_the_background_or_not() -> None:
    gateway = Gateway(lambda *_: [said("done")])
    gateway.gate = asyncio.Event()
    runner = runner_of(gateway)
    runner.configs = {
        "fixer": SubagentConfig(
            id="fixer",
            name="Fixer",
            role_title="Coder",
            description="Edits",
            system_prompt="You edit.",
            whitelisted_tools=["file_write"],
            isolation="none",
        )
    }
    ask = SubagentTaskRequest(role="fixer", task="Fix it")
    children = [asyncio.create_task(runner.run(ask, session_id="s1")) for _ in range(2)]
    await asyncio.sleep(0.1)

    assert len(gateway.requests) == 1
    gateway.gate.set()
    await asyncio.wait_for(asyncio.gather(*children), 30)
