"""A fail-over is a call of its own: its provider's key and address, and the same data rules."""

from __future__ import annotations

import json
import threading
import time
from collections.abc import Iterator
from dataclasses import dataclass, field

import pytest
import uvicorn
from agent_core.retry_policy import execute_stream_with_retry
from llm_gateway.gateway import LiteLLMGateway
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from specifications.interfaces.llm import (
    BYOKCredentials,
    ChatMessage,
    ModelRequest,
    ModelScope,
    ResolvedCredentials,
    StreamChunk,
    UsageEvent,
    current_model_scope,
)

PRIMARY = "anthropic/claude-sonnet-4-5"
PRIVATE_PRIMARY = "openrouter/anthropic/claude-sonnet-4.5"
SECOND = "openai/gpt-5"
KEYS = {name: f"invented-{name}-key" for name in ("anthropic", "openai", "openrouter")}


@dataclass
class Providers:
    """Both providers on one port: the first is always overloaded, the second answers."""

    url: str = ""
    seen: list[tuple[str, str]] = field(default_factory=list)


def _sse() -> Response:
    chunk = {
        "id": "c1",
        "object": "chat.completion.chunk",
        "created": 1,
        "model": "gpt-5",
        "choices": [{"index": 0, "delta": {"content": "from the second"}, "finish_reason": "stop"}],
    }
    body = f"data: {json.dumps(chunk)}\n\ndata: [DONE]\n\n"
    return Response(body, media_type="text/event-stream")


@pytest.fixture(scope="module")
def providers() -> Iterator[Providers]:
    state = Providers()

    async def serve(request: Request) -> Response:
        name = request.path_params["provider"]
        headers = request.headers
        presented = headers.get("x-api-key") or headers.get("authorization", "")
        state.seen.append((name, presented.removeprefix("Bearer ")))
        if name != "openai":
            error = {"type": "error", "error": {"type": "overloaded_error", "message": "busy"}}
            return JSONResponse(error, status_code=529)
        return _sse()

    app = Starlette(routes=[Route("/{provider}/{path:path}", serve, methods=["POST"])])
    server = uvicorn.Server(uvicorn.Config(app, port=0, log_level="critical", ws="none"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    while not server.started:
        time.sleep(0.02)
    state.url = f"http://127.0.0.1:{server.servers[0].sockets[0].getsockname()[1]}"
    yield state
    server.should_exit = True
    thread.join(timeout=10)


class _Ledger:
    def __init__(self) -> None:
        self.models: list[str] = []

    async def record(self, event: UsageEvent) -> None:
        self.models.append(event.model)


class _Keys:
    def __init__(self, url: str) -> None:
        self._url = url

    async def resolve(self, scope: ModelScope, model: str) -> ResolvedCredentials:
        provider = model.split("/", 1)[0]
        credentials = BYOKCredentials(
            provider=provider, api_key=KEYS[provider], api_base=f"{self._url}/{provider}"
        )
        return ResolvedCredentials(credentials=credentials, key_source="org")


async def _ask(
    providers: Providers, primary: str = PRIMARY, **rules: bool
) -> tuple[str, str, list[str]]:
    """``(text, model that answered, models billed)`` of one call that may fail over."""
    providers.seen.clear()
    gateway = LiteLLMGateway()
    gateway.credential_resolver = _Keys(providers.url)
    ledger = _Ledger()
    gateway.usage_sink = ledger

    def feed(collected: list[str], chunk: StreamChunk) -> None:
        if chunk.error:
            raise RuntimeError(chunk.error)
        collected.append(chunk.text_delta or "")

    request = ModelRequest(
        model=primary,
        fallback_models=[SECOND],
        messages=[ChatMessage(role="user", content="hi")],
        max_retries=0,
        temperature=None,  # a turn leaves the provider's own unless someone chose one
    )
    token = current_model_scope.set(ModelScope(org_id="org", user_id="usr", **rules))
    try:
        collected, model = await execute_stream_with_retry(
            gateway, request, list, feed, session_id="s", delays=()
        )
    finally:
        current_model_scope.reset(token)
    return "".join(collected), model, ledger.models


async def test_the_second_provider_receives_only_its_own_key_and_is_billed(
    providers: Providers,
) -> None:
    text, model, ledger = await _ask(providers)
    assert (text, model) == ("from the second", SECOND)
    assert providers.seen == [
        ("anthropic", KEYS["anthropic"]),
        ("openai", KEYS["openai"]),
    ]
    assert ledger == [SECOND]


async def test_a_fail_over_that_cannot_follow_the_data_rules_is_never_called(
    providers: Providers,
) -> None:
    # OpenRouter can be asked for zero retention, OpenAI cannot.
    with pytest.raises(RuntimeError, match="busy"):  # the chosen model's own error
        await _ask(providers, PRIVATE_PRIMARY, zero_retention=True)
    assert providers.seen == [("openrouter", KEYS["openrouter"])]
