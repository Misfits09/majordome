"""What the loop tells a person, and what it takes from their answer."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

from agent_core.context import ExecutionContext, current_execution_ctx
from agent_core.orchestrator import AsyncReActOrchestrator
from agent_core.progress import ABORT_TURN, LoopDetectionResult
from agent_core.tools.registry import ToolRegistry
from agent_core.turn_stop import TurnStop
from api.events import AsyncIOEventBus
from api.store import InMemorySessionStore
from sandbox_driver.fake_driver import FakeSandboxDriver
from turn_harness import ScriptedModel, run_turn

from specifications.interfaces.agent import HookSpec, TurnCallbacks, TurnPolicy
from specifications.interfaces.llm import ToolDefinition


async def _loop_question(answer_options: list[str], text: str | None) -> tuple[bool, str]:
    orchestrator = AsyncReActOrchestrator(
        gateway=ScriptedModel(), registry=ToolRegistry(driver=FakeSandboxDriver())
    )
    context = ExecutionContext(session_id="s", event_queue=asyncio.Queue(), parent_model="m")
    context.policy = TurnPolicy(permission_mode="ask")
    stop = TurnStop()
    context.callbacks = TurnCallbacks(stop=stop)
    queue: asyncio.Queue[Any] = asyncio.Queue()
    run = SimpleNamespace(session_id="s", exec_ctx=context, event_queue=queue, next_notes=[])
    stuck = LoopDetectionResult(level=2, reason="stuck", suggested_nudge="")
    asking = asyncio.create_task(orchestrator._handle_progress_decision(run, stuck))  # type: ignore[arg-type]
    question = await queue.get()
    await orchestrator.submit_question_answer(
        "s", question.payload["question_id"], answer_options, text
    )
    await asking
    return stop.stopped, " ".join(run.next_notes)


async def test_only_the_abort_option_stops_a_turn_stuck_in_a_loop() -> None:
    cancelled, note = await _loop_question([], "do not abort, try the other flag")
    assert not cancelled and "try the other flag" in note

    assert (await _loop_question([ABORT_TURN], None))[0]


async def test_a_thought_is_shown_as_reasoning() -> None:
    outcome = await run_turn("think_shown", script=[("think", {"thought": "Check the lock."})])

    shown = "".join(e.payload["delta"] for e in outcome.events_of("reasoning_token"))
    assert "Check the lock." in shown


async def test_the_forced_final_answer_carries_the_same_tools_as_the_steps() -> None:
    model = ScriptedModel(script=[("file_read", {"path": "a"})])
    orchestrator = AsyncReActOrchestrator(
        gateway=model, registry=ToolRegistry(driver=FakeSandboxDriver(), session_id="s")
    )
    async for _ in orchestrator.process_user_turn(
        "s", "read a", whitelisted_tools=["file_read"], max_turns=1
    ):
        pass

    step, final = model.requests[0], model.requests[1]
    assert final.tool_choice == "none"
    assert [t.name for t in final.tools or []] == [t.name for t in step.tools or []]


async def test_a_hook_names_itself_to_an_agent_without_a_sandbox() -> None:
    registry = ToolRegistry(driver=FakeSandboxDriver(), session_id="s")
    context = ExecutionContext(session_id="s", event_queue=asyncio.Queue(), parent_model="m")
    context.policy = TurnPolicy(
        sandbox_enabled=False,
        hooks=(HookSpec(event="pre_tool", match="*", command="./audit.sh", timeout_seconds=5),),
    )
    token = current_execution_ctx.set(context)
    try:
        assert "Reasoning checkpoint recorded" in await registry.call_tool(
            "think", {"thought": "x"}
        )
        refused = await registry.call_tool("web_fetch", {"url": "https://example.test"})
    finally:
        current_execution_ctx.reset(token)

    assert "./audit.sh" in refused and "web_fetch" in refused


def _two_gates(registry: ToolRegistry, _store: InMemorySessionStore) -> None:
    """A tool that raises two approvals at once, as two parallel subagents do."""

    async def two_gates() -> str:
        ctx = current_execution_ctx.get()
        assert ctx is not None and ctx.callbacks.approval is not None
        answers = await asyncio.gather(
            ctx.callbacks.approval("deploy", "one", "high"),
            ctx.callbacks.approval("deploy", "two", "high"),
        )
        return " / ".join(answers)

    registry.register_dynamic_tool(
        ToolDefinition(name="two_gates", description="", parameters_json_schema={"type": "object"}),
        two_gates,
    )


async def _until(condition: Any) -> None:
    for _ in range(500):
        if await condition():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("never happened")


async def test_the_session_stays_marked_while_one_of_two_gates_is_open() -> None:
    store, bus = InMemorySessionStore(), AsyncIOEventBus()
    held: list[AsyncReActOrchestrator] = []
    turn = asyncio.create_task(
        run_turn(
            "two_gates",
            script=[("two_gates", {})],
            tools=_two_gates,
            store=store,
            bus=bus,
            on_orchestrator=held.append,
        )
    )

    def asked() -> list[str]:
        events, _ = bus.replay_since("session_two_gates", 0)
        return [e.payload["action_id"] for e in events if e.event_type.value == "approval_required"]

    async def both_asked() -> bool:
        return len(asked()) == 2

    async def marked() -> str:
        record = await store.get_session("session_two_gates")
        return str((record.metadata or {}).get("awaiting_input") or "") if record else ""

    await _until(both_asked)
    first, second = asked()
    await held[0].submit_human_approval("session_two_gates", first, True)
    await asyncio.sleep(0.1)
    assert await marked() == "approval"
    await held[0].submit_human_approval("session_two_gates", second, True)
    outcome = await turn

    assert not (outcome.session.metadata or {}).get("awaiting_input")
