"""What leaves the gateway for a provider, and how often: parameters a model accepts, one owner
for retries, silent calls, output schemas, signed reasoning and too-large requests."""

import asyncio
from typing import Any

import aiohappyeyeballs
import litellm
import llm_gateway.gateway
import pytest
from agent_core import retry_policy
from agent_core.retry_policy import execute_stream_with_retry
from config_engine.model_defaults import PROVIDER_TIERS
from llm_gateway.call_params import accepts
from llm_gateway.errors import is_context_overflow
from llm_gateway.gateway import LiteLLMGateway
from llm_gateway.reasoning import merge_reasoning_blocks
from llm_gateway.structured import generate_structured
from pydantic import BaseModel

from specifications.interfaces.llm import (
    BYOKCredentials,
    ChatMessage,
    ModelExecutionError,
    ModelRequest,
    ModelRules,
    ModelScope,
    ToolDefinition,
    UsageEvent,
    current_model_scope,
)
from tests.fake_provider import FakeProvider, Reply


class Ledger:
    def __init__(self) -> None:
        self.events: list[UsageEvent] = []

    async def record(self, event: UsageEvent) -> None:
        self.events.append(event)


class Rules:
    def __init__(self, rules: ModelRules) -> None:
        self.rules = rules

    async def resolve(self, scope: ModelScope) -> ModelRules:
        return self.rules


def bound() -> None:
    """Bind a scope for the rest of the test (each runs in its own context)."""
    current_model_scope.set(ModelScope(org_id="o", user_id="u", session_id="s"))


def request_to(url: str, model: str = "openai/gpt-4o", **changes: Any) -> ModelRequest:
    return ModelRequest(
        model=model,
        messages=[ChatMessage(role="user", content="hello")],
        credentials=BYOKCredentials(
            provider=model.split("/")[0], api_key="sk-invented", api_base=url
        ),
        **changes,
    )


async def collect(gateway: LiteLLMGateway, request: ModelRequest) -> list[Any]:
    return [chunk async for chunk in gateway.chat_stream(request)]


TIER_MODELS = sorted(
    {m for t in PROVIDER_TIERS.values() for m in (t.default, t.fast, t.economy, t.frontier)}
    | {"openai/gpt-4o", "openai/gpt-4.1", "anthropic/claude-3-5-haiku-20241022"}
    | {"groq/llama-3.3-70b-versatile", "mistral/codestral-latest", "ollama_chat/llama3"}
)


@pytest.mark.parametrize("model", TIER_MODELS)
def test_every_model_accepts_every_kind_of_request(model: str) -> None:
    """A fixed background temperature or a default reasoning effort must never make LiteLLM
    refuse the whole call before it is sent."""
    gateway = LiteLLMGateway()
    tool = ToolDefinition(name="t", description="d", parameters_json_schema={"type": "object"})
    for changes in (
        {"temperature": 0.2, "reasoning_effort": "medium", "tools": [tool]},
        {"temperature": 0.0, "max_tokens": 80},
        {"temperature": 0.1, "reasoning_effort": "low"},
    ):
        kwargs = gateway._completion_kwargs(
            model,
            ModelRequest(model=model, messages=[ChatMessage(role="user", content="x")], **changes),
        )
        params = {
            key: kwargs[key]
            for key in ("temperature", "reasoning_effort", "max_tokens")
            if key in kwargs
        }
        name, provider, _, _ = litellm.get_llm_provider(model)
        litellm.utils.get_optional_params(model=name, custom_llm_provider=provider, **params)


def test_a_temperature_is_kept_where_the_model_takes_it() -> None:
    gateway = LiteLLMGateway()
    request = ModelRequest(model="openai/gpt-4o", messages=[], temperature=0.3)
    assert gateway._completion_kwargs("openai/gpt-4o", request)["temperature"] == 0.3
    assert not accepts("openai/gpt-6-luna", temperature=0.2)
    assert "temperature" not in gateway._completion_kwargs("openai/gpt-6-luna", request)


async def test_an_outage_costs_one_request_per_try(monkeypatch: pytest.MonkeyPatch) -> None:
    async def no_pause(seconds: float) -> None:
        return None

    monkeypatch.setattr(retry_policy, "_pause", no_pause)
    monkeypatch.setenv("MAJORDOME_PROVIDER_WAIT_SECONDS", "0")
    with FakeProvider(lambda body: Reply(status=503)) as provider:

        async def feed(collector: list[Any], chunk: Any) -> None:
            if chunk.error:
                raise ModelExecutionError(chunk.error)

        with pytest.raises(ModelExecutionError):
            await execute_stream_with_retry(
                LiteLLMGateway(),
                request_to(provider.url, fallback_models=["openai/gpt-4o-mini"]),
                list,
                feed,
                "s",
                delays=(0.0, 0.0, 0.0),
            )
    assert [r["model"] for r in provider.requests] == ["gpt-4o"] * 4 + ["gpt-4o-mini"] * 4


async def test_a_silent_model_is_called_once_and_its_cost_recorded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bound()
    monkeypatch.setenv("MAJORDOME_PROVIDER_WAIT_SECONDS", "0")
    gateway = LiteLLMGateway()
    ledger = gateway.usage_sink = Ledger()
    with FakeProvider(lambda body: Reply(delay=1.5)) as provider:
        request = request_to(provider.url)
        request.timeout = 0.3  # type: ignore[attr-defined]

        async def feed(collector: list[Any], chunk: Any) -> None:
            if chunk.error:
                raise ModelExecutionError(chunk.error)

        with pytest.raises(ModelExecutionError, match="sent nothing"):
            await execute_stream_with_retry(gateway, request, list, feed, "s", delays=(0.0, 0.0))
    assert len(provider.requests) == 1
    [event] = ledger.events
    assert event.estimated and event.prompt_tokens > 0 and event.cost_usd > 0


async def test_a_stream_that_stalls_mid_answer_is_retried(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def no_pause(seconds: float) -> None:
        return None

    monkeypatch.setattr(retry_policy, "_pause", no_pause)
    replies = iter([Reply(stall=1.5), Reply()])
    with FakeProvider(lambda body: next(replies)) as provider:
        request = request_to(provider.url)
        request.timeout = 0.3  # type: ignore[attr-defined]

        async def feed(collector: list[str], chunk: Any) -> None:
            if chunk.error:
                raise ModelExecutionError(chunk.error)
            collector.append(chunk.text_delta or "")

        answer, _ = await execute_stream_with_retry(
            LiteLLMGateway(), request, list, feed, "s", delays=(0.0,)
        )
    assert len(provider.requests) == 2
    assert "".join(answer) == "ok"


async def test_a_call_that_never_connected_is_not_recorded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def never_connects(*args: Any, **kwargs: Any) -> None:
        await asyncio.sleep(30)

    bound()
    monkeypatch.setattr(aiohappyeyeballs, "start_connection", never_connects)
    monkeypatch.setattr(llm_gateway.gateway, "CONNECT_SECONDS", 0.2)
    gateway = LiteLLMGateway()
    ledger = gateway.usage_sink = Ledger()
    [failure] = await collect(gateway, request_to("http://127.0.0.1:9/v1", max_retries=0))
    assert failure.error and "Timeout" in failure.error
    assert ledger.events == []


def test_a_reasoning_model_may_think_before_it_speaks() -> None:
    gateway = LiteLLMGateway()
    thinking = ModelRequest(model="openai/gpt-6.1-sol", messages=[], reasoning_effort="high")
    plain = ModelRequest(model="openai/gpt-4o", messages=[])
    assert gateway._completion_kwargs(thinking.model, thinking)["timeout"].read > 500
    assert gateway._completion_kwargs(plain.model, plain)["timeout"].read < 120


class Titled(BaseModel):
    title: str
    note: str = ""


async def test_a_structured_call_is_strict_and_survives_a_refused_schema() -> None:
    def reply(body: dict[str, Any]) -> Reply:
        if "response_format" in body:
            return Reply(status=400, error="Invalid schema for response_format 'Titled'")
        return Reply(deltas=[{"content": '{"title": "Fix the build"}'}])

    with FakeProvider(reply) as provider:
        result = await generate_structured(LiteLLMGateway(), request_to(provider.url), Titled)
    assert result.title == "Fix the build"
    schema = provider.requests[0]["response_format"]["json_schema"]["schema"]
    assert schema["additionalProperties"] is False and schema["required"] == ["title", "note"]
    assert len(provider.requests) == 2 and "response_format" not in provider.requests[1]


async def test_openrouter_reasoning_is_sent_back_signed() -> None:
    model = "openrouter/anthropic/claude-sonnet-5.5"
    detail = {"type": "reasoning.text", "index": 0, "format": "anthropic-claude-v1"}
    pieces = [
        {"reasoning_details": [{**detail, "text": "Look at "}]},
        {"reasoning_details": [{**detail, "text": "the file."}]},
        {"reasoning_details": [{**detail, "text": "", "signature": "sig-invented"}]},
        {"content": "Reading it."},
    ]
    call = {"id": "t1", "type": "function", "function": {"name": "f", "arguments": "{}"}}
    with FakeProvider(lambda body: Reply(deltas=pieces)) as provider:
        gateway = LiteLLMGateway()
        request = request_to(provider.url, model)
        blocks: list[dict[str, Any]] = []
        for chunk in await collect(gateway, request):
            assert chunk.error is None
            if chunk.reasoning_blocks:
                merge_reasoning_blocks(blocks, chunk.reasoning_blocks)
        request.messages += [
            ChatMessage(role="assistant", reasoning_blocks=blocks, tool_calls=[call]),
            ChatMessage(role="tool", tool_call_id="t1", content="done"),
        ]
        await collect(gateway, request)
    sent = provider.requests[1]["messages"][1]
    assert sent["reasoning_details"] == [
        {**detail, "text": "Look at the file.", "signature": "sig-invented"}
    ]
    assert "thinking_blocks" not in sent


@pytest.mark.parametrize(
    "status, message",
    [
        (400, "This endpoint's maximum context length is 200000 tokens. However, you requested"),
        (400, 'Provider returned error: {"error":{"message":"prompt is too long: 210000 tokens"}}'),
        (413, "request_too_large: Request exceeds the maximum size"),
        (400, "input length exceeds the context length"),
    ],
)
async def test_a_request_too_large_is_named_so_the_turn_compacts(status: int, message: str) -> None:
    with FakeProvider(lambda body: Reply(status=status, error=message)) as provider:
        for model in ("openrouter/deepseek/deepseek-v4-pro", "openai/gpt-4o"):
            [chunk] = await collect(
                LiteLLMGateway(), request_to(provider.url, model, max_retries=0)
            )
            assert chunk.finish_reason == "context_window_exceeded", chunk.error


def test_other_refusals_are_not_taken_for_overflow() -> None:
    for message in ("max_tokens must be at least 1", "Invalid tool schema", "rate limit reached"):
        error = litellm.exceptions.BadRequestError(message, model="m", llm_provider="openai")
        assert not is_context_overflow(error)


async def test_no_call_reaches_a_provider_the_rules_exclude() -> None:
    """Subagent roles, fast and fail-over models all pass the same gate as the main model."""
    bound()
    gateway = LiteLLMGateway()
    gateway.rules_resolver = Rules(
        ModelRules(provider_allowlist=("openrouter",), forbidden_models=("*-v4-pro",))
    )
    ledger = gateway.usage_sink = Ledger()
    with FakeProvider() as provider:
        for model in (
            "deepseek/deepseek-v4-flash",
            "openai/gpt-6-luna",
            "gpt-4o",
            "openrouter/deepseek/deepseek-v4-pro",
        ):
            [chunk] = await collect(gateway, request_to(provider.url, model))
            assert chunk.finish_reason == "error"
        with pytest.raises(Exception, match="not permitted"):
            await gateway.embed("text-embedding-3-small", ["x"])
        assert provider.requests == [] and ledger.events == []
        await collect(gateway, request_to(provider.url, "openrouter/openai/gpt-6-luna"))
    assert len(provider.requests) == 1


async def test_preferences_never_weaken_a_data_rule() -> None:
    preferences = (("openrouter/*", {"data_collection": "allow", "zdr": False, "order": ["a"]}),)
    token = current_model_scope.set(
        ModelScope(org_id="o", user_id="u", provider_preferences=preferences)
    )
    gateway = LiteLLMGateway()
    gateway.rules_resolver = Rules(ModelRules(zero_retention=True))
    try:
        with FakeProvider() as provider:
            await collect(gateway, request_to(provider.url, "openrouter/openai/gpt-6-luna"))
    finally:
        current_model_scope.reset(token)
    assert provider.requests[0]["provider"] == {
        "data_collection": "deny",
        "zdr": True,
        "order": ["a"],
    }


@pytest.mark.parametrize("model", ["gemini/gemini-4-argon", "google/gemini-4-argon"])
async def test_a_region_refuses_providers_that_cannot_be_told_it(model: str) -> None:
    [chunk] = await collect(
        LiteLLMGateway(), ModelRequest(model=model, messages=[], region="europe-west1")
    )
    assert chunk.error and "region" in chunk.error and "Vertex" not in chunk.error
