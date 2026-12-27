"""What either agent loop does with each kind of model reply: the turn's own, and a subagent's.

One set of scenarios for both, through their entry points (``process_user_turn`` and
``SubagentRunner.run``): a rule about replies that holds in one loop holds in the other.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from typing import Any

import pytest
from agent_core.context import ExecutionContext, current_execution_ctx
from agent_core.orchestrator import AsyncReActOrchestrator
from agent_core.subagents import SubagentRunner
from agent_core.tools.registry import ToolRegistry
from agent_core.truncation import MAX_CUT_RETRIES, MAX_EMPTY_RETRIES
from api.services.transcript import InMemoryTranscriptStore
from llm_gateway.tokens import estimated_usage
from sandbox_driver.fake_driver import FakeSandboxDriver

from specifications.interfaces.agent import (
    AgentEvent,
    GenerationParams,
    SubagentConfig,
    SubagentTaskRequest,
    SubagentTranscriptRecord,
    TurnCallbacks,
    TurnPolicy,
)
from specifications.interfaces.llm import (
    CONTEXT_WINDOW_EXCEEDED,
    ChatMessage,
    LLMGatewayProtocol,
    ModelRequest,
    StreamChunk,
    ToolDefinition,
)

Reply = list[StreamChunk]
LEAK = '<tool_call>{"name": "probe"}</tool_call>'
SUMMARY = (
    "## Objective\n- the task\n\n## Work State\n### Completed\n- probes\n\n"
    "## Next Move\n1. go on\n\n## Important Context\n- none"
)


def _say(text: str, reason: str = "stop") -> Reply:
    # In small pieces, as a provider streams it.
    pieces = [StreamChunk(text_delta=text[at : at + 5]) for at in range(0, len(text), 5)]
    return [*pieces, StreamChunk(is_finished=True, finish_reason=reason)]


def _call(*arguments: str, text: str = "", reason: str = "tool_calls", cost: float = 0) -> Reply:
    calls = [
        StreamChunk(
            tool_call_delta={
                "index": index,
                "id": f"call_{index}",
                "function": {"name": "probe", "arguments": raw},
            }
        )
        for index, raw in enumerate(arguments)
    ]
    usage = {"prompt_tokens": 10, "completion_tokens": 10} if cost else None
    end = StreamChunk(is_finished=True, finish_reason=reason, token_usage=usage, cost_usd=cost)
    return [*([StreamChunk(text_delta=text)] if text else []), *calls, end]


PROBE = _call("{}")
CUT_CALL = _call('{"path": "a", "conte', reason="length")
CUT_REPORT = _call('{"path": "a", "conte', text="Reporting now.", reason="length")
EMPTY = _say("")
DONE = _say("The work is finished.")


class _Model(LLMGatewayProtocol):
    """Replies in order, the last one again and again; one request (by number) is too long for it."""

    def __init__(self, *replies: Reply, too_long: int = -1) -> None:
        self.replies = replies
        self.too_long = too_long
        self.requests: list[ModelRequest] = []
        self.answered = 0

    async def chat_stream(self, request: ModelRequest) -> AsyncIterator[StreamChunk]:
        if not request.stream:
            yield StreamChunk(text_delta=SUMMARY)
            return
        self.requests.append(request)
        assert len(self.requests) < 60, "not bounded"
        if len(self.requests) - 1 == self.too_long:
            yield StreamChunk(
                is_finished=True, finish_reason=CONTEXT_WINDOW_EXCEEDED, error="too long"
            )
            return
        self.answered += 1
        for chunk in self.replies[min(self.answered, len(self.replies)) - 1]:
            yield chunk

    async def check_budget(self, *args: Any) -> bool:
        return True

    async def record_usage(self, *args: Any, **kwargs: Any) -> None:
        return None


@dataclass
class _Ended:
    answer: str
    shown: str
    log: list[tuple[str, str]]
    probes: int
    usage: list[dict[str, Any]]
    status: str


class _Registry(ToolRegistry):
    """One tool, which counts its runs."""

    def __init__(self) -> None:
        super().__init__(driver=FakeSandboxDriver(), session_id="s")
        self.probes = 0

        async def probe() -> str:
            self.probes += 1
            return f"probe {self.probes}"

        schema = {"type": "object", "properties": {}}
        self.register_dynamic_tool(ToolDefinition("probe", "Probes.", schema), probe)


def _shown(events: list[AgentEvent], event_type: str) -> str:
    return "".join(
        e.payload["delta"]
        for e in events
        if e.event_type == event_type and not e.payload["is_reasoning"]
    )


def _usage(events: list[AgentEvent]) -> list[dict[str, Any]]:
    return [e.payload for e in events if e.event_type == "model_usage"]


async def _turn(model: _Model, steps: int = 40, cap: float | None = None) -> _Ended:
    registry, log = _Registry(), InMemoryTranscriptStore()
    orchestrator = AsyncReActOrchestrator(model, registry, "acme/model", transcript_store=log)
    events = [
        event
        async for event in orchestrator.process_user_turn(
            "s", "do it", max_turns=steps, policy=TurnPolicy(max_turn_cost_usd=cap)
        )
    ]
    said = [(m.role, m.content or "") for m in await log.load("s", "default_org")]
    answers = [e.payload["content"] for e in events if e.event_type == "answer"]
    return _Ended(
        (answers or [said[-1][1]])[-1],
        _shown(events, "thought"),
        said,
        registry.probes,
        _usage(events),
        [e.payload["status"] for e in events if e.event_type == "status"][-1],
    )


async def _subagent(model: _Model, steps: int = 40, cap: float | None = None) -> _Ended:
    registry, records = _Registry(), list[SubagentTranscriptRecord]()

    async def persist(record: SubagentTranscriptRecord) -> None:
        records.append(record)

    worker = SubagentConfig(
        id="worker", name="W", role_title="W", description="", system_prompt="Work.",
        max_turns=steps, max_cost_usd=cap or 0, whitelisted_tools=["probe"],
    )  # fmt: skip
    queue: asyncio.Queue[AgentEvent | None] = asyncio.Queue()
    context = ExecutionContext(session_id="s", event_queue=queue, parent_model="acme/model")
    context.callbacks = TurnCallbacks(subagent_transcript_persister=persist)
    token = current_execution_ctx.set(context)
    try:
        result = await SubagentRunner(model, registry, configs={"worker": worker}).run(
            SubagentTaskRequest(role="worker", task="do it"), "s", queue
        )
    finally:
        current_execution_ctx.reset(token)
    events: list[AgentEvent] = []
    while not queue.empty():
        if (event := queue.get_nowait()) is not None:
            events.append(event)
    said = [(m["role"], m["content"] or "") for m in records[0].messages]
    shown = _shown(events, "subagent_progress")
    return _Ended(result.summary, shown, said, registry.probes, _usage(events), result.status)


Loop = Callable[..., Awaitable[_Ended]]
# A subagent that gives up tells its parent so; a turn is over, and its answer says why.
GAVE_UP = {_turn: "completed", _subagent: "partial"}
both_loops = pytest.mark.parametrize("loop", [_turn, _subagent], ids=["turn", "subagent"])


def _told(request: ModelRequest) -> str:
    """What the request ends with, after the last thing the model said or a tool answered."""
    said: list[str] = []
    for message in reversed(request.messages):
        if message.role != "user":
            break
        said.append(message.content or "")
    return "\n".join(reversed(said))


def _whole(messages: list[ChatMessage]) -> str:
    return "\n".join(m.content or "" for m in messages)


@both_loops
async def test_a_cut_call_does_not_run_and_is_explained(loop: Loop) -> None:
    model = _Model(CUT_CALL, PROBE, DONE)
    ended = await loop(model)

    assert "cut off at the output token limit while writing a call to `probe`" in _told(
        model.requests[1]
    )
    assert ended.probes == 1 and ended.answer == "The work is finished."


@both_loops
async def test_a_call_cut_beside_a_whole_one_is_explained_after_the_results(loop: Loop) -> None:
    model = _Model(_call("{}", '{"path": "a', reason="length"), DONE)
    ended = await loop(model)

    assert ended.probes == 1
    assert "cut off at the output token limit" in _told(model.requests[1])


@both_loops
async def test_calls_that_stay_cut_end_it_with_the_reason(loop: Loop) -> None:
    model = _Model(CUT_CALL)
    ended = await loop(model)

    assert len(model.requests) == MAX_CUT_RETRIES + 1
    assert "Cut off again" in _told(model.requests[2])
    assert "were cut off before their end" in ended.answer
    asked_again = sum("ut off" in text for role, text in ended.log if role == "user")
    assert asked_again == MAX_CUT_RETRIES, "nothing is noted that the model was never told"


@both_loops
@pytest.mark.parametrize("text", ["", " \n\n "], ids=["nothing", "blank"])
async def test_empty_replies_in_a_row_end_it_with_the_reason(loop: Loop, text: str) -> None:
    model = _Model(_say(text))
    ended = await loop(model)

    assert len(model.requests) == MAX_EMPTY_RETRIES + 1
    assert "Your last reply was empty" in _told(model.requests[1])
    assert ended.answer.startswith("I stopped here: the model returned empty replies")


@both_loops
async def test_empty_replies_between_steps_that_work_do_not_add_up(loop: Loop) -> None:
    ended = await loop(_Model(*[EMPTY, PROBE] * 5, DONE))

    assert ended.probes == 5 and ended.answer == "The work is finished."


@both_loops
async def test_empty_replies_and_cut_calls_in_turn_do_not_go_on_for_ever(loop: Loop) -> None:
    cut = [StreamChunk(text_delta="Writing it."), *CUT_CALL]
    model = _Model(*[EMPTY, cut] * 20)
    ended = await loop(model)

    assert len(model.requests) == 2 * MAX_EMPTY_RETRIES + 1
    assert "I stopped here" in ended.answer


@both_loops
async def test_a_reply_cut_while_reasoning_is_told_the_steps_left(loop: Loop) -> None:
    model = _Model(_say("", "length"), DONE)
    await loop(model, steps=5)

    assert "You have 4 steps remaining" in _told(model.requests[1])


@both_loops
async def test_a_call_written_as_text_is_asked_for_again_and_shown_to_no_one(loop: Loop) -> None:
    model = _Model(_say(f"Probing. {LEAK}"), PROBE, DONE)
    ended = await loop(model)

    assert "wrote tool calls as text" in _told(model.requests[1])
    assert LEAK not in _whole(model.requests[-1].messages) and "tool_call" not in ended.shown
    assert "Probing." in ended.shown
    assert ended.probes == 1 and ended.answer == "The work is finished."


@both_loops
async def test_a_model_that_only_writes_calls_as_text_is_stopped_with_the_reason(
    loop: Loop,
) -> None:
    model = _Model(_say(LEAK))
    ended = await loop(model)

    assert len(model.requests) == 3
    assert "wrote a tool call as text instead of making it" in ended.answer
    assert not any(LEAK in text for _, text in ended.log)
    assert ended.status == GAVE_UP[loop]


@both_loops
async def test_call_markup_beside_a_real_call_is_dropped(loop: Loop) -> None:
    model = _Model(_call("{}", text=f"Probing. {LEAK}"), DONE)
    ended = await loop(model)

    assert ended.probes == 1
    assert ("assistant", "Probing.") in ended.log
    assert LEAK not in _whole(model.requests[1].messages)


@both_loops
@pytest.mark.parametrize(
    ("then", "account"),
    [(_say(LEAK), "as text"), (CUT_CALL, "none of them ran")],
    ids=["leaked", "cut"],
)
async def test_what_was_answered_before_it_gives_up_is_kept(
    loop: Loop, then: Reply, account: str
) -> None:
    ended = await loop(_Model(_say("The cause is the lock.", "length"), then))

    assert ended.answer.startswith("The cause is the lock.\n\n") and account in ended.answer
    assert ended.answer.count("The cause is the lock.") == 1


FAILS = [StreamChunk(is_finished=True, finish_reason="error", error="no such model")]


@pytest.mark.parametrize(
    "then", [_say(f"Reporting now. {LEAK}"), CUT_REPORT], ids=["leaked", "cut"]
)
@pytest.mark.parametrize(
    ("ending", "status"), [(None, "partial"), (EMPTY, "completed"), (FAILS, "failed")]
)
async def test_a_subagents_answer_outlives_what_it_says_when_asked_to_report_it(
    then: Reply, ending: Reply | None, status: str
) -> None:
    replies = [_say("The cause is the lock."), then, *([ending] if ending else [])]
    ended = await _subagent(_Model(*replies))

    assert ended.answer.startswith("The cause is the lock.") and ended.status == status
    assert "Reporting now" not in ended.answer


@both_loops
async def test_the_last_answer_is_never_a_call_written_as_text(loop: Loop) -> None:
    ended = await loop(_Model(PROBE, _say(f"The cause is the lock. {LEAK}")), steps=1)

    assert ended.answer == "The cause is the lock."


async def test_a_stop_as_the_cost_limit_is_told_keeps_what_the_person_read() -> None:
    log = InMemoryTranscriptStore()
    model = _Model(_call("{}", text="hello world", cost=2.0))
    orchestrator = AsyncReActOrchestrator(model, _Registry(), "acme/model", transcript_store=log)
    async for event in orchestrator.process_user_turn(
        "s", "do it", policy=TurnPolicy(max_turn_cost_usd=1.0)
    ):
        if event.event_type == "thought" and "$1.00" in event.payload["delta"]:
            await orchestrator.cancel_turn("s")

    assert "hello world" in _whole(await log.load("s", "default_org"))


def _probes(count: int) -> list[Reply]:
    return [_call("{}", text=f"Probe number {n}.") for n in range(count)]


@both_loops
@pytest.mark.parametrize("steps", [40, 10], ids=["a_step", "the_last_answer"])
async def test_a_request_over_the_window_is_compacted_and_made_once_more(
    loop: Loop, steps: int
) -> None:
    probes = [_call("{}", text=f"Probe number {n}.") for n in range(10)]
    model = _Model(*probes, DONE, too_long=10)
    ended = await loop(model, steps=steps)

    assert len(model.requests[11].messages) < len(model.requests[10].messages)
    assert ended.probes == 10 and ended.answer == "The work is finished."


@pytest.mark.parametrize(("loop", "probes"), [(_turn, 0), (_subagent, 1)], ids=["turn", "subagent"])
async def test_the_step_that_reaches_the_cost_limit(loop: Loop, probes: int) -> None:
    """The turn ends there, its calls not run. A subagent's run, then it is asked to report."""
    model = _Model(_call("{}", cost=2.0), DONE)
    ended = await loop(model, cap=1.0)

    assert ended.probes == probes and len(model.requests) == 1 + probes
    assert ("$1.00" in ended.answer) == (loop is _turn)


@both_loops
async def test_a_call_whose_provider_counts_nothing_is_estimated_from_what_was_sent(
    loop: Loop,
) -> None:
    model = _Model(PROBE, DONE)
    ended = await loop(model)

    for request, usage in zip(model.requests, ended.usage, strict=True):
        prompt, _ = estimated_usage(
            request.model, list(request.messages), list(request.tools or []), ""
        )
        assert usage["prompt_tokens"] == prompt


async def test_a_step_asked_again_to_decide_is_estimated_with_the_note_that_asked() -> None:
    model = _Model([StreamChunk(reasoning_delta="Let me weigh this option. " * 60)], DONE)
    orchestrator = AsyncReActOrchestrator(model, _Registry(), "acme/model")
    policy = TurnPolicy(generation=GenerationParams(reasoning_step_limit_tokens=100))
    usage = _usage([e async for e in orchestrator.process_user_turn("s", "do it", policy=policy)])

    for request, counted in zip(model.requests, usage, strict=True):
        prompt, _ = estimated_usage(
            request.model, list(request.messages), list(request.tools or []), ""
        )
        assert counted["prompt_tokens"] == prompt
    assert len(usage) == 2 and usage[1]["prompt_tokens"] > usage[0]["prompt_tokens"]
