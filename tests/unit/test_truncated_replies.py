"""A reply cut off at the output-token limit never runs its half-written tool call."""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any

import pytest
from agent_core.orchestrator import AsyncReActOrchestrator
from agent_core.subagents import SubagentRunner
from agent_core.tools.registry import ToolRegistry
from agent_core.truncation import MAX_CONTINUATIONS, MAX_CUT_RETRIES
from sandbox_driver.fake_driver import FakeSandboxDriver
from turn_harness import run_turn

from specifications.interfaces.agent import SubagentTaskRequest
from specifications.interfaces.llm import LLMGatewayProtocol, ModelRequest, StreamChunk

CUT = '{"path": "big.py", "content": "def main():\\n    print(\'unfinished'


class _CutOffOnce(LLMGatewayProtocol):
    def __init__(self) -> None:
        self.requests: list[ModelRequest] = []

    async def chat_stream(self, request: ModelRequest) -> AsyncIterator[StreamChunk]:
        self.requests.append(request)
        if len(self.requests) == 1:
            yield StreamChunk(
                tool_call_delta={
                    "index": 0,
                    "id": "c1",
                    "function": {"name": "file_write", "arguments": CUT},
                }
            )
            yield StreamChunk(is_finished=True, finish_reason="length")
            return
        yield StreamChunk(text_delta="I will write it in parts.")

    async def check_budget(self, *args: Any) -> bool:
        return True

    async def record_usage(self, *args: Any, **kwargs: Any) -> None:
        return None


async def test_the_cut_call_is_not_run_and_the_model_is_told_to_split_it() -> None:
    model = _CutOffOnce()
    driver = FakeSandboxDriver()
    orchestrator = AsyncReActOrchestrator(model, ToolRegistry(driver=driver, session_id="s_cut"))

    async for _ in orchestrator.process_user_turn("s_cut", "write big.py"):
        pass

    assert "big.py" not in driver.file_snapshot("s_cut")
    reminder = model.requests[1].messages[-1].content or ""
    assert "cut off at the output token limit" in reminder and "`file_write`" in reminder
    history = orchestrator.conversations.resident["s_cut"]
    assert not any(m.tool_calls for m in history), "nothing half-written is recorded"


async def test_a_delegate_is_told_the_same() -> None:
    model = _CutOffOnce()
    registry = ToolRegistry(driver=FakeSandboxDriver(), session_id="s_cut_sub")
    runner = SubagentRunner(gateway=model, registry=registry)

    result = await runner.run(
        SubagentTaskRequest(role="researcher", task="write big.py"), "s_cut_sub", None
    )

    notes = [m.content or "" for m in model.requests[1].messages if m.role == "user"]
    assert any("cut off at the output token limit" in n for n in notes)
    assert result.tool_calls_count == 0 and "in parts" in result.summary


class _DanglingPrefaceOnce(LLMGatewayProtocol):
    def __init__(self) -> None:
        self.requests: list[ModelRequest] = []

    async def chat_stream(self, request: ModelRequest) -> AsyncIterator[StreamChunk]:
        self.requests.append(request)
        if len(self.requests) == 1:
            yield StreamChunk(
                text_delta="Continuing the investigation — querying SigNoz for broker activity:"
            )
            yield StreamChunk(is_finished=True, finish_reason="stop")
            return
        yield StreamChunk(text_delta="Root cause identified: NATS consumers decoded raw proto.")
        yield StreamChunk(is_finished=True, finish_reason="stop")

    async def check_budget(self, *args: Any) -> bool:
        return True

    async def record_usage(self, *args: Any, **kwargs: Any) -> None:
        return None


async def test_dangling_tool_preface_continues_instead_of_ending_turn() -> None:
    model = _DanglingPrefaceOnce()
    driver = FakeSandboxDriver()
    orchestrator = AsyncReActOrchestrator(
        model, ToolRegistry(driver=driver, session_id="s_preface")
    )

    events = [
        event async for event in orchestrator.process_user_turn("s_preface", "investigate logs")
    ]

    assert len(model.requests) == 2
    reminder = model.requests[1].messages[-1].content or ""
    assert "ended with ':' as if about to call a tool" in reminder
    assert any(
        e.event_type == "status" and e.payload.get("discard_partial") is True for e in events
    )
    history = orchestrator.conversations.resident["s_preface"]
    assert history[-1].content == "Root cause identified: NATS consumers decoded raw proto."


async def test_a_cut_answer_is_finished_and_joined_into_one() -> None:
    parts = [
        ("part", "The cause is that the ", "length"),
        ("part", "lock is never ", "incomplete"),
        ("say", "released."),
    ]
    outcome = await run_turn("answer_in_parts", steps=parts)

    answer = "The cause is that the lock is never released."
    assert outcome.session.conversation_history[-1].content == answer
    assert "Continue exactly where it stopped" in outcome.request_notes(1)


async def test_an_answer_that_stays_cut_says_so() -> None:
    parts = [("part", f"part {i} ", "length") for i in range(9)]
    outcome = await run_turn("answer_stays_cut", steps=parts)

    answer = outcome.session.conversation_history[-1].content
    assert answer.startswith("part 0 part 1 part 2 part 3")
    assert "incomplete" in answer and "output token limit" in answer
    assert len([r for r in outcome.model.requests if r.tools]) == MAX_CONTINUATIONS + 1


@pytest.mark.parametrize(
    ("after", "steps", "account"),
    [
        ("empty", [("empty", "length")] * 3, "This answer is incomplete"),
        ("stopped", [("empty", "stop")] * 3, "This answer is incomplete"),
        ("leaked", [("say", '<tool_call>{"name": "x"}</tool_call>')] * 3, "as text"),
        ("cut_calls", [("cut_call", "file_write")] * 4, "none of them ran"),
    ],
)
async def test_a_part_of_an_answer_survives_a_turn_that_gives_up(
    after: str, steps: list[tuple[str, str]], account: str
) -> None:
    part = ("part", "The cause is the lock.", "length")
    outcome = await run_turn(f"part_then_{after}", steps=[part, *steps])

    answer = outcome.session.conversation_history[-1].content
    assert answer.startswith("The cause is the lock.\n\n") and account in answer
    assert answer.count("The cause is the lock.") == 1 and "has no answer" not in answer


async def test_a_model_that_keeps_resending_a_cut_call_is_stopped_with_an_explanation() -> None:
    outcome = await run_turn("cut_for_ever", steps=[("cut_call", "file_write")] * 30)

    assert len([r for r in outcome.model.requests if r.tools]) == MAX_CUT_RETRIES + 1
    assert "Cut off again" in outcome.request_notes(2)
    assert "cut off before their end" in outcome.session.conversation_history[-1].content


async def test_a_delegate_that_keeps_resending_a_cut_call_stops_too() -> None:
    class _AlwaysCut(_CutOffOnce):
        async def chat_stream(self, request: ModelRequest) -> AsyncIterator[StreamChunk]:
            self.requests.clear()  # the first reply again, every time
            self.sent += 1
            assert self.sent < 20, "not bounded"
            async for chunk in super().chat_stream(request):
                yield chunk

        sent = 0

    model = _AlwaysCut()
    registry = ToolRegistry(driver=FakeSandboxDriver(), session_id="s_cut_loop")
    result = await SubagentRunner(gateway=model, registry=registry).run(
        SubagentTaskRequest(role="researcher", task="write big.py"), "s_cut_loop", None
    )

    assert model.sent == MAX_CUT_RETRIES + 1
    assert result.status == "partial" and "cut off before their end" in result.summary
