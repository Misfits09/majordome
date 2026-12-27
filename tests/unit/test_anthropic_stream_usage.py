"""An Anthropic stream reports its real usage, prompt-cache reads and writes included, through
LiteLLM and the gateway: run against a local stand-in for the Messages API."""

from __future__ import annotations

import json
import threading
from collections.abc import Iterator
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import pytest
from api.services.settings import save_org_config
from llm_gateway.gateway import LiteLLMGateway

from specifications.interfaces.llm import (
    BYOKCredentials,
    ChatMessage,
    ModelRequest,
    current_model_scope,
)
from tests.turn_harness import run_turn

USAGE = {
    "input_tokens": 1200,
    "cache_read_input_tokens": 30000,
    "cache_creation_input_tokens": 2000,
}
EVENTS: list[dict[str, Any]] = [
    {
        "type": "message_start",
        "message": {
            "id": "m1",
            "type": "message",
            "role": "assistant",
            "model": "claude-sonnet-5-5",
            "content": [],
            "stop_reason": None,
            "stop_sequence": None,
            "usage": {**USAGE, "output_tokens": 1},
        },
    },
    {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
    {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "Hi"}},
    {"type": "content_block_stop", "index": 0},
    {
        "type": "message_delta",
        "delta": {"stop_reason": "end_turn"},
        "usage": {"output_tokens": 487},
    },
    {"type": "message_stop"},
]


@pytest.fixture
def anthropic_api() -> Iterator[tuple[str, list[dict[str, Any]]]]:
    received: list[dict[str, Any]] = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_: Any) -> None:
            return None

        def do_POST(self) -> None:
            received.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            for event in EVENTS:
                self.wfile.write(f"event: {event['type']}\ndata: {json.dumps(event)}\n\n".encode())

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_address[1]}", received
    server.shutdown()


async def test_an_anthropic_stream_reports_cache_reads_and_writes(
    anthropic_api: tuple[str, list[dict[str, Any]]],
) -> None:
    base, received = anthropic_api
    request = ModelRequest(
        model="anthropic/claude-sonnet-5-5",
        messages=[
            ChatMessage(role="system", content="Stable instructions. " * 400, cacheable=True),
            ChatMessage(role="user", content="hello"),
        ],
        credentials=BYOKCredentials(provider="anthropic", api_key="sk-ant-test", api_base=base),
        temperature=None,
    )

    final = [c async for c in LiteLLMGateway().chat_stream(request) if c.is_finished][-1]

    assert final.token_usage is not None, "the stream's usage was lost"
    assert final.token_usage["cache_read_tokens"] == 30000
    assert final.token_usage["cache_creation_tokens"] == 2000
    assert final.token_usage["completion_tokens"] == 487
    sent = received[0]
    assert "stream_options" not in sent, "the option must stay inside LiteLLM"
    assert sent["system"][0]["cache_control"] == {"type": "ephemeral"}


def _hour_long(call: Any) -> list[bool]:
    """For each cache breakpoint of a call the provider received, whether it asks for the hour."""
    if isinstance(call, list):
        return [mark for item in call for mark in _hour_long(item)]
    if not isinstance(call, dict):
        return []
    own = [call["cache_control"].get("ttl") == "1h"] if "cache_control" in call else []
    return own + [mark for value in call.values() for mark in _hour_long(value)]


@pytest.mark.setting("models.prompt_cache_duration")
async def test_an_hour_long_cache_is_asked_for_and_billed_when_the_organization_chose_it(
    anthropic_api: tuple[str, list[dict[str, Any]]], monkeypatch: pytest.MonkeyPatch
) -> None:
    base, received = anthropic_api
    org = "prompt_cache_duration"
    bill: list[float] = []
    for duration in ("5m", "1h"):
        await save_org_config(None, org, "models", {"prompt_cache_duration": duration}, [])
        turn = await run_turn(org, model_choice="anthropic/claude-sonnet-5-5")
        written = {f"ephemeral_{duration}_input_tokens": USAGE["cache_creation_input_tokens"]}
        monkeypatch.setitem(
            EVENTS[0]["message"], "usage", {**USAGE, "output_tokens": 1, "cache_creation": written}
        )
        request = replace(
            turn.model.requests[0],
            credentials=BYOKCredentials(provider="anthropic", api_key="sk-ant-test", api_base=base),
        )
        gateway = LiteLLMGateway()
        token = current_model_scope.set(turn.model.scopes[0])
        try:
            final = [c async for c in gateway.chat_stream(request) if c.is_finished][-1]
            elsewhere = gateway._completion_kwargs("bedrock/anthropic.claude-sonnet-5-5", request)
        finally:
            current_model_scope.reset(token)
        assert final.token_usage is not None
        bill.append(gateway._usage_cost(request.model, final.token_usage))
        assert not any(_hour_long(elsewhere)), "a provider that may refuse it is not asked"

    short, long = (_hour_long(call) for call in received)
    assert len(short) >= 3 and not any(short), "tools, instructions and the conversation"
    assert len(long) == len(short) and all(long), "a longer mark may not follow a shorter one"
    input_price = LiteLLMGateway()._cost_usd("anthropic/claude-sonnet-5-5", 1_000_000, 0)
    assert bill[1] - bill[0] == pytest.approx(0.75 * 2000 * input_price / 1e6, abs=1e-5)
