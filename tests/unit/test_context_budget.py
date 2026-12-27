"""The context budget counts what a request really sends, and survives an overflow.

Tool-call arguments (a large ``file_write``), reasoning, images and the tool schemas all count;
the provider's own measurement is a floor; an organization can size models the platform does
not know; and a request the provider refuses as too large is compacted and retried once.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from functools import partial
from typing import Any

import pytest
from agent_core.context import ContextManager, render_transcript
from agent_core.orchestrator import AsyncReActOrchestrator
from agent_core.retry_policy import execute_stream_with_retry
from agent_core.tools.registry import ToolRegistry
from api.services.settings import save_org_config
from llm_gateway.tokens import request_tokens
from sandbox_driver.fake_driver import FakeSandboxDriver

from specifications.interfaces.llm import (
    CONTEXT_WINDOW_EXCEEDED,
    ChatMessage,
    LLMGatewayProtocol,
    ModelRequest,
    StreamChunk,
    ToolDefinition,
)
from tests.turn_harness import run_turn


def _write_call(index: int, size: int) -> list[ChatMessage]:
    words = " ".join(f"line{index}_{n}" for n in range(size // 8))
    arguments = json.dumps({"path": f"f{index}.txt", "content": words})
    return [
        ChatMessage(
            role="assistant",
            tool_calls=[
                {"id": f"c{index}", "function": {"name": "file_write", "arguments": arguments}}
            ],
        ),
        ChatMessage(role="tool", content="ok", tool_call_id=f"c{index}"),
    ]


def test_tool_call_arguments_and_schemas_are_counted() -> None:
    manager = ContextManager()
    plain = [ChatMessage(role="user", content="hi")]
    with_write = [*plain, *_write_call(1, 40_000)]
    tools = [ToolDefinition("big", "d" * 4000, {"type": "object"})]

    assert (
        manager.count_tokens("gpt-4o", with_write) > manager.count_tokens("gpt-4o", plain) + 5_000
    )
    assert (
        manager.count_tokens("gpt-4o", plain, tools) > manager.count_tokens("gpt-4o", plain) + 500
    )


@pytest.mark.parametrize(
    "overrides, model, expected",
    [
        ((("acme/internal-*", 32_000),), "acme/internal-7b", 32_000),
        ((("acme/internal-7b", 8_000),), "ACME/internal-7b", 8_000),
        ((), "openrouter/deepseek/deepseek-v4.1-flash", 1_048_576),
        ((), "someone/unknown-model", 128_000),
    ],
)
def test_the_organizations_size_wins_then_the_library_then_a_family(
    overrides: tuple[tuple[str, int], ...], model: str, expected: int
) -> None:
    assert ContextManager().get_model_context_limit(model, overrides) == expected


async def test_a_conversation_made_of_large_writes_is_compacted() -> None:
    manager = ContextManager()
    messages = [ChatMessage(role="system", content="S"), ChatMessage(role="user", content="go")]
    for index in range(12):
        messages += _write_call(index, 4_000)

    compacted = await manager.enforce_hygiene_async(
        "acme/small", messages, overrides=(("acme/small", 12_000),)
    )

    # Older writes lose their content first (pruning), and compaction follows if that is not
    # enough: either way the request shrinks.
    before = manager.count_tokens("acme/small", messages)
    assert manager.count_tokens("acme/small", compacted) < before / 2
    assert "chars omitted" in json.dumps([m.tool_calls for m in compacted if m.tool_calls])


async def test_the_providers_measurement_is_a_floor() -> None:
    manager = ContextManager()
    messages = [ChatMessage(role="system", content="S"), ChatMessage(role="user", content="go")]
    for index in range(6):
        messages += _write_call(index, 10)

    untouched = await manager.enforce_hygiene_async(
        "acme/m", messages, overrides=(("acme/m", 100_000),)
    )
    compacted = await manager.enforce_hygiene_async(
        "acme/m", messages, measured_tokens=95_000, overrides=(("acme/m", 100_000),)
    )

    assert untouched == messages and len(compacted) < len(messages)


class _OverflowingModel(LLMGatewayProtocol):
    """Refuses requests above ``limit`` messages as too large, like a provider would."""

    def __init__(self, limit: int) -> None:
        self.limit = limit
        self.requests: list[ModelRequest] = []

    async def chat_stream(self, request: ModelRequest) -> AsyncIterator[StreamChunk]:
        self.requests.append(request)
        if len(request.messages) > self.limit:
            yield StreamChunk(
                is_finished=True,
                finish_reason=CONTEXT_WINDOW_EXCEEDED,
                error="This model's maximum context length is exceeded",
            )
            return
        yield StreamChunk(text_delta="answer after compaction")

    async def check_budget(self, *args: Any) -> bool:
        return True

    async def record_usage(self, *args: Any, **kwargs: Any) -> None:
        return None


async def _turn(orchestrator: AsyncReActOrchestrator, session: str) -> list[str]:
    seen: list[str] = []
    async for event in orchestrator.process_user_turn(session, "continue", max_turns=3):
        if event.event_type == "thought" and not event.payload.get("is_reasoning"):
            seen.append(event.payload["delta"])
        if event.event_type == "status" and event.payload.get("state") == "error":
            seen.append("ERROR")
    return seen


async def test_a_request_refused_as_too_large_is_compacted_and_retried_once() -> None:
    model = _OverflowingModel(limit=12)
    orchestrator = AsyncReActOrchestrator(
        model, ToolRegistry(driver=FakeSandboxDriver(), session_id="s_over")
    )
    history = orchestrator.conversations.resident.setdefault("s_over", [])
    history.append(ChatMessage(role="user", content="start"))
    for index in range(10):
        history += _write_call(index, 50)

    output = "".join(await _turn(orchestrator, "s_over"))

    # The compaction's own summary requests carry tool_choice "none" (or no tools, flattened).
    react = [r for r in model.requests if r.tools and r.tool_choice != "none"]
    assert "answer after compaction" in output
    assert len(react) == 2 and len(react[1].messages) <= 12, "one retry, on the compacted history"


class _OverloadedThenOverflowingModel(_OverflowingModel):
    """The chosen model is always overloaded, and the fail-over has the smaller window."""

    async def chat_stream(self, request: ModelRequest) -> AsyncIterator[StreamChunk]:
        if request.model != "acme/backup":
            yield StreamChunk(is_finished=True, finish_reason="error", error="529 overloaded")
            return
        async for chunk in super().chat_stream(request):
            yield chunk


async def test_a_request_too_large_for_the_fail_over_is_compacted_and_retried(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "agent_core.model_reply.execute_stream_with_retry",
        partial(execute_stream_with_retry, delays=()),
    )
    model = _OverloadedThenOverflowingModel(limit=12)
    orchestrator = AsyncReActOrchestrator(
        model, ToolRegistry(driver=FakeSandboxDriver(), session_id="s_over_failover")
    )
    orchestrator.requests.fallback_models = ["acme/backup"]
    history = orchestrator.conversations.resident.setdefault("s_over_failover", [])
    history.append(ChatMessage(role="user", content="start"))
    for index in range(10):
        history += _write_call(index, 50)

    assert "answer after compaction" in "".join(await _turn(orchestrator, "s_over_failover"))


async def test_a_second_refusal_ends_the_turn_with_an_error() -> None:
    model = _OverflowingModel(limit=1)
    orchestrator = AsyncReActOrchestrator(
        model, ToolRegistry(driver=FakeSandboxDriver(), session_id="s_over2")
    )
    history = orchestrator.conversations.resident.setdefault("s_over2", [])
    history.append(ChatMessage(role="user", content="start"))
    for index in range(10):
        history += _write_call(index, 50)

    assert "ERROR" in await _turn(orchestrator, "s_over2")
    steps = [r for r in model.requests if r.tools and r.tool_choice != "none"]
    assert len(steps) == 2, "no second retry"


@pytest.mark.setting("models.context_windows")
async def test_an_organizations_context_window_decides_when_a_turn_compacts() -> None:
    org = "wire_context_windows"
    await save_org_config(None, org, "models", {"context_windows": {"*": 2_000}}, [])
    script = [("list_dir", {"path": "."})] * 6

    outcome = await run_turn(org, script=script)

    compacted = [
        r
        for r in outcome.model.requests
        if any("Compacted" in (m.content or "") for m in r.messages)
    ]
    assert compacted, "a 2,000-token window forces compaction during the turn"
    unbounded = await run_turn("wire_context_windows_default", script=script)
    assert not any(
        "Compacted" in (m.content or "") for r in unbounded.model.requests for m in r.messages
    )


@pytest.mark.setting("models.context_target_tokens")
async def test_the_context_target_compacts_below_a_larger_model_window() -> None:
    org = "wire_context_target"
    await save_org_config(
        None,
        org,
        "models",
        {"context_windows": {"*": 1_000_000}, "context_target_tokens": 2_000},
        [],
    )
    script = [("list_dir", {"path": "."})] * 6

    outcome = await run_turn(org, script=script)

    assert any(
        "Compacted" in (m.content or "") for r in outcome.model.requests for m in r.messages
    ), "a 2,000-token target compacts although the window is 1M tokens"
    whole_window = "wire_context_target_off"
    await save_org_config(
        None,
        whole_window,
        "models",
        {"context_windows": {"*": 1_000_000}, "context_target_tokens": 0},
        [],
    )
    unbounded = await run_turn(whole_window, script=script)
    assert not any(
        "Compacted" in (m.content or "") for r in unbounded.model.requests for m in r.messages
    )


async def test_status_event_carries_context_limits_and_thresholds() -> None:
    org = "status_context_test"
    await save_org_config(
        None,
        org,
        "models",
        {"context_windows": {"*": 1_000_000}, "context_target_tokens": 500_000},
        [],
    )
    outcome = await run_turn(org, script=[("list_dir", {"path": "."})])
    status_events = [
        e
        for e in outcome.events
        if getattr(e.event_type, "value", str(e.event_type)) == "status_changed"
        and "context_limit" in e.payload
    ]
    assert status_events, "status_changed events with context limits must be emitted"
    payload = status_events[0].payload
    assert payload["context_limit"] == 500_000
    assert payload["context_model_limit"] == 1_000_000
    assert payload["context_target_tokens"] == 500_000
    assert payload["context_tier2_tokens"] == int(500_000 * 0.70)
    assert payload["context_tier3_tokens"] == int(500_000 * 0.85)


async def test_the_gauge_counts_the_whole_request_against_the_organizations_thresholds() -> None:
    org = "status_context_thresholds"
    await save_org_config(
        None,
        org,
        "models",
        {
            "context_windows": {"*": 200_000},
            "context_target_tokens": 0,
            "context_prune_percent": 50,
            "context_compact_percent": 60,
        },
        [],
    )
    outcome = await run_turn(org, steps=[("say", "Done.")])

    figures = [e.payload for e in outcome.events if "context_limit" in e.payload]
    assert figures[-1].get("final"), "the closing event replaces the figures of the page"
    assert {(p["context_tier2_tokens"], p["context_tier3_tokens"]) for p in figures} == {
        (100_000, 120_000)
    }
    saved = outcome.session.metadata["active_context"]
    assert (saved["tier2_tokens"], saved["tier3_tokens"]) == (100_000, 120_000)

    request = outcome.model.requests[0]
    sent = request_tokens(request.model, request.messages, request.tools)
    assert figures[0]["context_tokens"] == pytest.approx(sent, rel=0.05), (
        "before the first call the figure holds the prompt and the tools too"
    )


def test_the_summarized_transcript_keeps_call_arguments_and_the_start_of_the_work() -> None:
    first = ChatMessage(role="user", content="Decision: keep the HTTP routes, move reads only")
    edit = ChatMessage(
        role="assistant",
        tool_calls=[
            {
                "id": "c1",
                "type": "function",
                "function": {"name": "file_edit", "arguments": '{"path": "gateway/routes.go"}'},
            }
        ],
    )
    filler = [ChatMessage(role="tool", content="x" * 600, tool_call_id=f"t{i}") for i in range(400)]

    text = render_transcript([first, edit, *filler], max_chars=20_000)

    assert "file_edit" in text and "gateway/routes.go" in text
    assert "keep the HTTP routes" in text
    assert len(text) < 21_000
