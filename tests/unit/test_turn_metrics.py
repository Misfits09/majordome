"""A finished turn's trace says how it spent its time and context, measured in a real turn."""

from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import replace
from typing import Any

import pytest
from agent_core.orchestrator import AsyncReActOrchestrator
from agent_core.tools.registry import ToolRegistry
from api.db.store import TurnTraceRecord
from api.turns import finalise
from sandbox_driver.fake_driver import FakeSandboxDriver

from specifications.interfaces.agent import GenerationParams, TurnPolicy
from specifications.interfaces.llm import StreamChunk
from tests.turn_harness import ScriptedModel, run_turn

REASONING = " ".join(f"Checking candidate file {i} for the handler." for i in range(20))


async def test_a_real_turn_records_its_steps_reasoning_and_fixed_overhead(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    saved: list[TurnTraceRecord] = []

    async def keep(_db: Any, trace: TurnTraceRecord) -> None:
        saved.append(trace)

    monkeypatch.setattr(finalise, "persist_turn_trace", keep)

    await run_turn(
        "turn_metrics",
        steps=[("think_and_call", REASONING, "bash", {"command": "ls"}), ("say", "Done.")],
    )

    metrics = saved[-1].tokens["metrics"]
    assert metrics["steps"] == 2
    assert metrics["reasoning_chars"] == len(REASONING) == metrics["max_step_reasoning_chars"]
    assert metrics["tool_calls"] == 1 and metrics["model_ms"] >= 0
    # The system prompt and the tool definitions are counted, not the conversation.
    assert metrics["overhead_tokens"] > 1000


async def test_the_trace_says_what_the_fixed_overhead_is_made_of_and_which_window_applied(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    saved: list[TurnTraceRecord] = []

    async def keep(_db: Any, trace: TurnTraceRecord) -> None:
        saved.append(trace)

    monkeypatch.setattr(finalise, "persist_turn_trace", keep)

    await run_turn("turn_metrics_parts", steps=[("say", "Done.")])

    metrics = saved[-1].tokens["metrics"]
    assert metrics["overhead_system_tokens"] > 0 and metrics["overhead_tool_tokens"] > 0
    assert metrics["overhead_tools_sent"] > 5
    assert metrics["context_window"] > 0 and metrics["context_window_source"]


async def test_shell_commands_that_a_dedicated_tool_covers_are_counted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    saved: list[TurnTraceRecord] = []

    async def keep(_db: Any, trace: TurnTraceRecord) -> None:
        saved.append(trace)

    monkeypatch.setattr(finalise, "persist_turn_trace", keep)

    await run_turn(
        "turn_metrics_shell",
        steps=[
            (
                "think_and_call",
                "",
                "bash_exec",
                {"command": "grep -rn foo src", "cwd": "/workspace"},
            ),
            (
                "think_and_call",
                "",
                "bash_exec",
                {"command": "make test | tail -5", "cwd": "/workspace"},
            ),
            ("say", "Done."),
        ],
    )

    assert saved[-1].tokens["metrics"]["shell_file_operations"] == 1


class _LosesTheCache(ScriptedModel):
    """A provider whose third step finds neither the cache nor the reasoning it had signed."""

    async def chat_stream(self, request: Any) -> AsyncIterator[StreamChunk]:
        async for chunk in super().chat_stream(request):
            refused = chunk.is_finished and self.step_index == 3
            yield replace(chunk, reasoning_refused=refused)


@pytest.mark.parametrize("caches", [True, False])
async def test_steps_the_provider_reads_uncached_are_counted_not_told_to_the_agent(
    monkeypatch: pytest.MonkeyPatch, caches: bool
) -> None:
    saved: list[TurnTraceRecord] = []

    async def keep(_db: Any, trace: TurnTraceRecord) -> None:
        saved.append(trace)

    monkeypatch.setattr(finalise, "persist_turn_trace", keep)
    reads = [("cache_creation_tokens", 9_000), *[("cache_read_tokens", n) for n in (8_900, 0, 900)]]
    ls = ("call", "bash_exec", {"command": "ls"})
    usages = [{"prompt_tokens": 9_100, **({name: n} if caches else {})} for name, n in reads]
    model = _LosesTheCache(steps=[*[(*ls, u) for u in usages[:3]], ("say", "Done.", usages[3])])

    outcome = await run_turn(f"turn_metrics_cache_{caches}", model=model)

    metrics = saved[-1].tokens["metrics"]
    assert metrics["uncached_steps"] == (2 if caches else 0), "silence is not a missed cache"
    assert metrics["reasoning_refusals"] == 1
    assert "cache" not in str([e.payload for e in outcome.events_of("thought")]).lower()


async def test_the_thinking_budget_is_the_same_on_every_step_of_a_turn() -> None:
    """Another budget makes the provider read the whole conversation again."""
    script = [("file_read", {"path": "a.py"})] * 4 + [("bash_exec", {"command": "make"})]
    model = ScriptedModel(script=script)
    registry = ToolRegistry(driver=FakeSandboxDriver(), session_id="thinking")
    policy = TurnPolicy(generation=GenerationParams(thinking_budget_tokens=16_000))

    async for _ in AsyncReActOrchestrator(model, registry).process_user_turn(
        "thinking", "Fix it", model="anthropic/claude-sonnet-4-5", policy=policy
    ):
        pass

    assert [r.thinking_budget_tokens for r in model.requests] == [16_000] * 6
