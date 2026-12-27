"""Reasoning goes back to the providers that require it, in the form each one requires.

Anthropic-style extended thinking needs its signed thinking blocks with the tool calls they led
to (without them LiteLLM either drops thinking or the provider rejects the request); DeepSeek's
reasoning models need ``reasoning_content`` during a tool loop; other families take none.
Checked against LiteLLM's own request translation, offline.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any

import litellm
import pytest
from agent_core.notes import automatic_turn_prompt, render_notes
from agent_core.orchestrator import AsyncReActOrchestrator
from agent_core.tools.registry import ToolRegistry
from litellm.llms.anthropic.chat.transformation import AnthropicConfig
from llm_gateway.gateway import LiteLLMGateway, reasoning_replay
from llm_gateway.reasoning import merge_reasoning_blocks
from sandbox_driver.fake_driver import FakeSandboxDriver

from specifications.interfaces.llm import ChatMessage, LLMGatewayProtocol, ModelRequest, StreamChunk

SIGNED = {"type": "thinking", "thinking": "I should list it.", "signature": "sig-abc"}


def _conversation() -> list[ChatMessage]:
    call = [{"id": "c1", "type": "function", "function": {"name": "t", "arguments": "{}"}}]
    return [
        ChatMessage(role="system", content="S"),
        ChatMessage(role="user", content="old question"),
        ChatMessage(
            role="assistant",
            content=None,
            reasoning="old thought",
            tool_calls=[
                {"id": "c0", "type": "function", "function": {"name": "t", "arguments": "{}"}}
            ],
        ),
        ChatMessage(role="tool", content="r0", tool_call_id="c0"),
        ChatMessage(role="assistant", content="old answer"),
        ChatMessage(role="user", content="new question"),
        ChatMessage(
            role="assistant",
            content="Let me look.",
            reasoning="I should list it.",
            reasoning_blocks=[SIGNED],
            tool_calls=call,
        ),
        ChatMessage(role="tool", content="r1", tool_call_id="c1"),
    ]


def test_streamed_pieces_become_whole_signed_blocks() -> None:
    blocks: list[dict[str, Any]] = []
    merge_reasoning_blocks(blocks, [{"type": "thinking", "thinking": "I should "}])
    merge_reasoning_blocks(blocks, [{"type": "thinking", "thinking": "list it."}])
    merge_reasoning_blocks(blocks, [{"type": "thinking", "thinking": "", "signature": "sig-abc"}])
    merge_reasoning_blocks(blocks, [{"type": "redacted_thinking", "data": "xyz"}])

    assert blocks == [SIGNED, {"type": "redacted_thinking", "data": "xyz"}]


def test_anthropic_style_thinking_blocks_go_back_with_their_tool_calls() -> None:
    gateway = LiteLLMGateway()
    model = "anthropic/claude-sonnet-4-5"
    request = ModelRequest(model=model, messages=_conversation(), thinking_budget_tokens=2048)

    kwargs = gateway._completion_kwargs(model, request)
    translated = AnthropicConfig().transform_request(
        model="claude-sonnet-4-5",
        messages=kwargs["messages"],
        optional_params={"thinking": kwargs["thinking"], "max_tokens": 4096},
        litellm_params={},
        headers={},
    )

    assert "temperature" not in kwargs, "extended thinking takes only the default temperature"
    assert translated.get("thinking"), "thinking is kept for the whole tool loop"
    last_assistant = [m for m in translated["messages"] if m["role"] == "assistant"][-1]
    kinds = [block["type"] for block in last_assistant["content"]]
    assert kinds[0] == "thinking" and kinds[-1] == "tool_use"
    assert last_assistant["content"][0]["signature"] == "sig-abc"


def test_deepseek_gets_reasoning_content_during_the_current_tool_loop_only() -> None:
    model = "deepseek/deepseek-reasoner"
    formatted = LiteLLMGateway()._format_request_messages(_conversation(), model)

    assistants = [m for m in formatted if m["role"] == "assistant"]
    assert "reasoning_content" not in assistants[0], "an earlier turn's reasoning stays out"
    assert assistants[-1]["reasoning_content"] == "I should list it."
    assert all("thinking_blocks" not in m for m in formatted)


def test_deepseek_request_tokens_ignores_historical_reasoning() -> None:
    from dataclasses import replace

    from llm_gateway.tokens import request_tokens

    model = "deepseek/deepseek-reasoner"
    messages = _conversation()
    base_tokens = request_tokens(model, messages)

    bloated = list(_conversation())
    bloated[2] = replace(bloated[2], reasoning="old thought " * 5000)
    bloated_tokens = request_tokens(model, bloated)

    assert base_tokens == bloated_tokens, (
        "earlier turns' reasoning must not inflate DeepSeek token count"
    )


@pytest.mark.parametrize("model", ["openai/gpt-5", "gemini/gemini-2.5-pro", "mistral/large"])
def test_other_families_receive_no_reasoning(model: str) -> None:
    formatted = LiteLLMGateway()._format_request_messages(_conversation(), model)

    assert reasoning_replay(model) is None
    assert all("thinking_blocks" not in m and "reasoning_content" not in m for m in formatted)


def test_temperature_stays_for_requests_without_extended_thinking() -> None:
    gateway = LiteLLMGateway()
    plain = ModelRequest(
        model="anthropic/claude-sonnet-4-5", messages=_conversation(), temperature=0.2
    )
    openai = ModelRequest(
        model="openai/gpt-4o",
        messages=_conversation(),
        thinking_budget_tokens=1,
        temperature=0.2,
    )

    assert "temperature" in gateway._completion_kwargs(plain.model, plain)
    assert "temperature" in gateway._completion_kwargs(openai.model, openai)


class _ThinkingModel(LLMGatewayProtocol):
    def __init__(self) -> None:
        self.requests: list[ModelRequest] = []

    async def chat_stream(self, request: ModelRequest) -> AsyncIterator[StreamChunk]:
        self.requests.append(request)
        if len(self.requests) == 1:
            yield StreamChunk(
                reasoning_delta="I should ",
                reasoning_blocks=[{"type": "thinking", "thinking": "I should "}],
            )
            yield StreamChunk(
                reasoning_delta="list it.",
                reasoning_blocks=[{"type": "thinking", "thinking": "list it."}],
            )
            yield StreamChunk(reasoning_blocks=[{"type": "thinking", "signature": "sig-abc"}])
            yield StreamChunk(text_delta="Let me look.")
            yield StreamChunk(
                tool_call_delta={
                    "index": 0,
                    "id": "c1",
                    "function": {"name": "list_dir", "arguments": '{"path": "."}'},
                }
            )
            return
        yield StreamChunk(text_delta="done")

    async def check_budget(self, *args: Any) -> bool:
        return True

    async def record_usage(self, *args: Any, **kwargs: Any) -> None:
        return None


@pytest.mark.asyncio
async def test_the_next_step_carries_the_signed_reasoning_of_the_tool_call() -> None:
    model = _ThinkingModel()
    orchestrator = AsyncReActOrchestrator(
        model, ToolRegistry(driver=FakeSandboxDriver(), session_id="s_think")
    )

    async for _ in orchestrator.process_user_turn("s_think", "list the workspace"):
        pass

    caller = [m for m in model.requests[1].messages if m.role == "assistant"][-1]
    assert caller.tool_calls and caller.content == "Let me look."
    assert caller.reasoning == "I should list it."
    assert caller.reasoning_blocks == [
        {"type": "thinking", "thinking": "I should list it.", "signature": "sig-abc"}
    ]


STALE = (
    'AnthropicException - b\'{"type":"error","error":{"type":"invalid_request_error","message":'
    '"messages.27.content.0: Invalid `signature` in `thinking` block. The block is bound to a '
    "different conversation. Remove the block, or set ..\"}}'"
)


def _provider(monkeypatch: pytest.MonkeyPatch, refusals: list[str]) -> list[list[dict[str, Any]]]:
    """A provider refusing the first calls with ``refusals``; the messages of every call."""
    sent: list[list[dict[str, Any]]] = []

    async def acompletion(**kwargs: Any) -> AsyncIterator[Any]:
        sent.append(kwargs["messages"])
        if len(sent) <= len(refusals):
            raise litellm.exceptions.BadRequestError(
                refusals[len(sent) - 1], model="claude", llm_provider="anthropic"
            )

        async def stream() -> AsyncIterator[Any]:
            yield {"choices": []}

        return stream()

    monkeypatch.setattr(litellm, "acompletion", acompletion)
    return sent


async def _ask(messages: list[ChatMessage]) -> list[StreamChunk]:
    request = ModelRequest(model="anthropic/claude-opus-5-6", messages=messages)
    return [chunk async for chunk in LiteLLMGateway().chat_stream(request)]


async def test_reasoning_the_provider_calls_stale_is_dropped_once_for_the_turn(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sent = _provider(monkeypatch, [STALE])
    messages = _conversation()

    chunks = await _ask(messages)

    assert not any(chunk.error for chunk in chunks)
    assert [any("thinking_blocks" in m for m in call) for call in sent] == [True, False]
    assert [m.get("content") for m in sent[0]] == [m.get("content") for m in sent[1]]
    assert chunks[-1].reasoning_refused, "the turn's metrics count it"
    again = await _ask(messages)
    assert not again[-1].reasoning_refused
    assert len(sent) == 3, "the next step does not send the refused reasoning again"


async def test_other_refusals_and_a_second_one_are_reported(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sent = _provider(monkeypatch, ["max_tokens is too large"])
    assert (await _ask(_conversation()))[-1].error
    assert len(sent) == 1

    sent = _provider(monkeypatch, [STALE, STALE])
    assert (await _ask(_conversation()))[-1].error
    assert len(sent) == 2


@pytest.mark.parametrize(
    "model, opener, replayed",
    [
        # It reads the thinking of every earlier turn from its cache.
        ("anthropic/claude-opus-5-6", "and now?", True),
        ("bedrock/anthropic.claude-sonnet-4-6", "and now?", True),
        ("anthropic/claude-sonnet-4-5-20250929", "and now?", False),
        ("anthropic/claude-opus-4-20250514", "and now?", False),
        # A turn the platform opened is another turn; its notes are not.
        ("deepseek/deepseek-reasoner", automatic_turn_prompt("CI failed").content, False),
        ("deepseek/deepseek-reasoner", render_notes(["Five steps remain."]), True),
    ],
)
def test_reasoning_goes_back_as_far_as_the_model_keeps_it_and_is_counted_so(
    model: str, opener: str, replayed: bool
) -> None:
    from dataclasses import replace

    from llm_gateway.tokens import request_tokens

    messages = [*_conversation(), ChatMessage(role="user", content=opener)]
    formatted = LiteLLMGateway()._format_request_messages(messages, model)
    assert any("thinking_blocks" in m or "reasoning_content" in m for m in formatted) == replayed

    thought = " ".join(f"step {n} reads file {n * 7}." for n in range(1_000))
    signed = [{"type": "thinking", "thinking": thought, "signature": "s"}]
    longer = [
        replace(m, reasoning=thought, reasoning_blocks=signed) if m.tool_calls else m
        for m in messages
    ]
    more = request_tokens(model, longer) - request_tokens(model, messages)
    assert (more > 3_000) == replayed
