"""A member's or team's own model endpoint: public, never redirected, its errors not shown; and
a key never follows a new endpoint without being entered again."""

from __future__ import annotations

import gzip
import ipaddress
import json
import socket
import threading
import time
import tracemalloc
import uuid
from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import Any

import litellm
import pytest
import uvicorn
from agent_core.tools import safe_http
from agent_core.tools.safe_http import ResolvedTarget, public_endpoint
from api.services.model_credentials import (
    CredentialResolver,
    ModelCredentialStore,
    NewCredential,
    OwnerKind,
    shared_credential_store,
)
from fastapi.testclient import TestClient
from llm_gateway.errors import is_retryable_provider_error
from llm_gateway.gateway import LiteLLMGateway
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from specifications.interfaces.llm import (
    ChatMessage,
    ModelRequest,
    ModelScope,
    current_model_scope,
)

SECRET = "internal-only-document"
KEY = "invented-member-key"


@dataclass
class Network:
    """One server on two addresses: ``public`` is the endpoint a member names, ``internal`` what
    it must not reach."""

    public: str = ""
    internal: str = ""
    seen: list[str] = field(default_factory=list)
    behaviour: str = "answer"


# A hundred kilobytes that expand to a hundred megabytes (built before memory is watched).
BOMB = gzip.compress(bytes(100_000_000), compresslevel=9)


def _anthropic_stream(text: str) -> str:
    events: list[dict[str, object]] = [
        {
            "type": "message_start",
            "message": {
                "id": "m",
                "type": "message",
                "role": "assistant",
                "model": "m",
                "content": [],
                "usage": {"input_tokens": 1, "output_tokens": 1},
            },
        },
        {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
        {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": text}},
        {"type": "content_block_stop", "index": 0},
        {"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {}},
        {"type": "message_stop"},
    ]
    return "".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events)


@pytest.fixture(scope="module")
def network() -> Iterator[Network]:
    state = Network()

    async def serve(request: Request) -> Response:
        path = request.url.path
        state.seen.append(path)
        sent = (await request.body()).decode()
        if state.behaviour == "stale-reasoning" and '"thinking"' in sent and "signature" in sent:
            message = "thinking blocks are bound to a different conversation"
            return JSONResponse(
                {"type": "error", "error": {"type": "invalid_request_error", "message": message}},
                status_code=400,
            )
        if path.startswith("/internal") and not path.startswith("/internal-model"):
            return JSONResponse({"error": {"message": SECRET}}, status_code=404)
        if state.behaviour.startswith("redirect"):
            status = int(state.behaviour.removeprefix("redirect"))
            return Response(
                status_code=status, headers={"location": f"{state.internal}/internal{path}"}
            )
        if state.behaviour == "error":
            return JSONResponse({"error": {"message": SECRET}}, status_code=400)
        if state.behaviour == "bomb":
            return Response(BOMB, status_code=400, headers={"content-encoding": "gzip"})
        if state.behaviour.startswith("busy"):
            status = int(state.behaviour.removeprefix("busy"))
            return JSONResponse({"error": {"message": SECRET}}, status_code=status)
        if state.behaviour.startswith("refuse:"):
            message = state.behaviour.removeprefix("refuse:")
            return JSONResponse({"error": {"message": message}}, status_code=400)
        if state.behaviour == "too-long":
            message = f"This model's maximum context length is 8 tokens. {SECRET}"
            return JSONResponse({"error": {"message": message}}, status_code=400)
        chunk = {
            "id": "c",
            "object": "chat.completion.chunk",
            "created": 1,
            "model": "m",
            "choices": [{"index": 0, "delta": {"content": "hello"}, "finish_reason": "stop"}],
        }
        body = f"data: {json.dumps(chunk)}\n\ndata: [DONE]\n\n"
        if path.endswith("/messages"):
            body = _anthropic_stream("hello")
        return Response(body, media_type="text/event-stream")

    app = Starlette(routes=[Route("/{path:path}", serve, methods=["GET", "POST"])])
    server = uvicorn.Server(uvicorn.Config(app, log_level="critical", ws="none"))
    listeners = [
        socket.create_server(("127.0.0.1", 0)),
        socket.create_server(("::1", 0), family=socket.AF_INET6),
    ]
    thread = threading.Thread(target=server.run, args=(listeners,), daemon=True)
    thread.start()
    while not server.started:
        time.sleep(0.02)
    state.internal = f"http://127.0.0.1:{listeners[0].getsockname()[1]}"
    state.public = f"http://[::1]:{listeners[1].getsockname()[1]}"
    yield state
    server.should_exit = True
    thread.join(timeout=10)


@pytest.fixture(autouse=True)
def _one_public_address(monkeypatch: pytest.MonkeyPatch) -> None:
    """``::1`` stands for a public address; the other loopback address stays internal."""
    genuine = safe_http.is_public_address
    public = ipaddress.ip_address("::1")
    monkeypatch.setattr(
        safe_http, "is_public_address", lambda address: address == public or genuine(address)
    )


async def _ask(
    api_base: str,
    model: str = "openai/gpt-4o-mini",
    owner: OwnerKind = "member",
    history: tuple[ChatMessage, ...] = (),
) -> tuple[str, str, str]:
    """``(text, error, finish reason)`` of one call with a stored key naming ``api_base``."""
    store = ModelCredentialStore(None)
    await store.create(
        "org",
        NewCredential(
            owner_kind=owner,
            owner_user_id="usr" if owner == "member" else None,
            provider=model.split("/")[0],
            api_key=KEY,
            api_base=api_base,
        ),
    )
    gateway = LiteLLMGateway(endpoint_guard=public_endpoint)
    gateway.credential_resolver = CredentialResolver(None, store)
    request = ModelRequest(
        model=model,
        messages=[ChatMessage(role="user", content="hi"), *history],
        max_retries=0,
    )
    scope = ModelScope(org_id="org", user_id="usr")
    token = current_model_scope.set(scope)
    try:
        chunks = [chunk async for chunk in gateway.chat_stream(request)]
    finally:
        current_model_scope.reset(token)
    return (
        "".join(c.text_delta or "" for c in chunks),
        " ".join(c.error for c in chunks if c.error),
        chunks[-1].finish_reason or "",
    )


async def test_an_answer_from_a_public_endpoint_is_streamed_through(network: Network) -> None:
    network.seen.clear()
    network.behaviour = "answer"
    text, error, _ = await _ask(f"{network.public}/public")
    assert (text, error) == ("hello", "")
    assert network.seen == ["/public/chat/completions"]


@pytest.mark.parametrize(
    "model",
    [
        "openai/gpt-4o-mini",
        "anthropic/claude-sonnet-4-5",
        "deepseek/deepseek-chat",
        "mistral/mistral-small-latest",
    ],
)
@pytest.mark.parametrize("status", [303, 307])
async def test_a_redirect_reaches_nothing(network: Network, model: str, status: int) -> None:
    network.seen.clear()
    network.behaviour = f"redirect{status}"
    text, error, _ = await _ask(f"{network.public}/public", model)
    assert not [path for path in network.seen if path.startswith("/internal")]
    assert network.seen and error and not text and SECRET not in error


@pytest.mark.parametrize("model", ["anthropic/claude-sonnet-4-5", "mistral/mistral-small-latest"])
@pytest.mark.parametrize("status", [303, 307])
async def test_a_redirect_does_not_ride_a_connection_an_administrators_call_left_open(
    network: Network, model: str, status: int
) -> None:
    network.behaviour = "answer"
    text, _, _ = await _ask(f"{network.internal}/internal-model", model, owner="org")
    assert text == "hello"
    network.seen.clear()
    network.behaviour = f"redirect{status}"

    text, error, _ = await _ask(f"{network.public}/public", model)

    assert not [path for path in network.seen if path.startswith("/internal")]
    assert network.seen and error and not text


async def test_a_compressed_error_is_not_expanded(network: Network) -> None:
    network.behaviour = "bomb"
    await _ask(f"{network.public}/public")  # imports the model library before memory is watched
    tracemalloc.start()
    _, error, _ = await _ask(f"{network.public}/public")
    _, highest = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    assert "HTTP 400" in error
    assert highest < 10_000_000, f"held {highest} bytes of a compressed error"


async def test_an_endpoint_that_now_resolves_privately_is_not_called(network: Network) -> None:
    network.seen.clear()
    _, error, _ = await _ask(f"{network.internal}/internal")
    assert network.seen == [] and "public address" in error


async def test_an_organization_administrators_internal_endpoint_still_answers(
    network: Network,
) -> None:
    network.seen.clear()
    network.behaviour = "answer"
    text, _, _ = await _ask(f"{network.internal}/public", owner="org")
    assert text == "hello"


async def test_an_error_body_is_not_shown_but_a_full_window_is_still_recognised(
    network: Network,
) -> None:
    network.behaviour = "error"
    _, error, reason = await _ask(f"{network.public}/public")
    assert "HTTP 400" in error and SECRET not in error and reason == "error"

    network.behaviour = "too-long"
    _, error, reason = await _ask(f"{network.public}/public")
    assert SECRET not in error and reason == "context_window_exceeded"


@pytest.mark.parametrize(
    ("model", "base"),
    [
        ("mistral/mistral-small-latest", "/v1"),
        ("anthropic/claude-sonnet-4-5", "/v1/messages"),
        ("anthropic/claude-sonnet-4-5", ""),
        ("deepseek/deepseek-chat", "/v1"),
        ("openai/gpt-4o-mini", "/v1/"),
        ("gemini/gemini-2.5-flash", "/v1beta"),
    ],
)
async def test_a_guarded_call_is_the_one_a_direct_call_makes(
    network: Network, model: str, base: str
) -> None:
    network.behaviour = "answer"
    network.seen.clear()
    await _ask(f"{network.internal}/public{base}", model, owner="org")
    direct = list(network.seen)
    network.seen.clear()

    await _ask(f"{network.public}/public{base}", model)

    assert direct and network.seen == direct


async def test_reasoning_a_custom_endpoint_refuses_is_dropped_and_the_call_made_again(
    network: Network,
) -> None:
    network.behaviour = "stale-reasoning"
    network.seen.clear()
    block = {"type": "thinking", "thinking": "earlier", "signature": "invented-signature"}
    call = {"id": "t1", "type": "function", "function": {"name": "look", "arguments": "{}"}}
    history = (
        ChatMessage(role="assistant", content="", tool_calls=[call], reasoning_blocks=[block]),
        ChatMessage(role="tool", content="seen", tool_call_id="t1", name="look"),
    )

    text, error, _ = await _ask(
        f"{network.public}/public", "anthropic/claude-sonnet-4-5", history=history
    )

    assert (text, error) == ("hello", "")
    assert len(network.seen) == 2


@pytest.mark.parametrize(
    ("model", "message"),
    [
        ("anthropic/claude-sonnet-4-5", "input length and `max_tokens` exceed context limit"),
        (
            "gemini/gemini-2.5-flash",
            "input token count exceeds the maximum number of tokens allowed",
        ),
        ("mistral/mistral-small-latest", "Prompt is too long for the context window"),
    ],
)
async def test_every_providers_full_window_of_a_custom_endpoint_is_recognised(
    network: Network, model: str, message: str
) -> None:
    network.behaviour = f"refuse:{message}"

    _, error, reason = await _ask(f"{network.public}/public", model)

    assert reason == "context_window_exceeded" and message not in error


@pytest.mark.parametrize("status", [429, 503, 529])
async def test_a_busy_custom_endpoint_is_asked_again(network: Network, status: int) -> None:
    network.behaviour = f"busy{status}"
    _, error, _ = await _ask(f"{network.public}/public")
    assert SECRET not in error and is_retryable_provider_error(error)


async def test_the_model_library_is_given_the_address_the_member_named(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """LiteLLM picks the path and the authentication of some providers from the host."""
    asked: list[str] = []

    async def complete(**kwargs: Any) -> Any:
        asked.append(kwargs["api_base"])
        raise litellm.exceptions.NotFoundError("no", "m", "azure_ai")

    async def resolve(url: str) -> ResolvedTarget:
        return ResolvedTarget(host="x", address="203.0.113.1")

    monkeypatch.setattr(litellm, "acompletion", complete)
    monkeypatch.setattr(safe_http, "resolve_public_target", resolve)
    foundry = "https://majordome.services.ai.azure.com"
    await _ask(foundry, "azure_ai/mistral-large")
    assert asked == [foundry]


def _headers(user: str, role: str, org: str = "test_org") -> dict[str, str]:
    return {"X-Tenant-Org-Id": org, "X-Tenant-User-Id": user, "X-User-Role": role}


@pytest.mark.parametrize(
    ("path", "headers"),
    [
        ("/v1/user/credentials", _headers("endpoint_member", "developer")),
        ("/v1/admin/credentials", _headers("endpoint_admin", "admin")),
    ],
)
def test_a_new_endpoint_needs_the_key_again(
    client: TestClient,
    path: str,
    headers: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def anywhere(url: str) -> ResolvedTarget:
        return ResolvedTarget(host="x", address="203.0.113.1")

    monkeypatch.setattr("api.routers.credentials.resolve_public_target", anywhere)
    created = client.post(
        path,
        json={
            "provider": "openai",
            "api_key": "invented-first-key-AAAA",
            "label": uuid.uuid4().hex,
            "api_base": "https://one.example.com/v1",
        },
        headers=headers,
    )
    assert created.status_code == 200, created.text
    item = f"{path}/{created.json()['id']}"

    for changes in ({"api_base": "https://two.example.com/v1"}, {"clear_api_base": True}):
        refused = client.patch(item, json=changes, headers=headers)
        assert refused.status_code == 422 and "key again" in refused.text
    # The same endpoint, and anything else, need no key.
    same = {"api_base": "https://one.example.com/v1/", "label": "renamed"}
    assert client.patch(item, json=same, headers=headers).status_code == 200

    moved = client.patch(
        item,
        json={"api_base": "https://two.example.com/v1", "api_key": "invented-second-key-BBBB"},
        headers=headers,
    )
    assert moved.status_code == 200, moved.text
    assert moved.json()["fingerprint"] != created.json()["fingerprint"]
    assert moved.json()["api_base"] == "https://two.example.com/v1"
    client.delete(item, headers=headers)


def test_only_an_organization_administrator_makes_a_team_keys_endpoint_trusted(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def anywhere(url: str) -> ResolvedTarget:
        return ResolvedTarget(host="x", address="203.0.113.1")

    monkeypatch.setattr("api.routers.credentials.resolve_public_target", anywhere)
    admin = _headers("endpoint_admin", "admin")
    team = client.post("/v1/teams", json={"name": f"T {uuid.uuid4().hex[:8]}"}, headers=admin)
    assert team.status_code in (200, 201), team.text
    team_id = team.json()["id"]
    lead = _headers("endpoint_lead", "developer")
    client.get("/v1/me/access", headers=lead)
    added = client.put(
        f"/v1/teams/{team_id}/members/endpoint_lead", json={"role": "admin"}, headers=admin
    )
    assert added.status_code in (200, 201), added.text

    app = client.app
    store = shared_credential_store(getattr(app.state, "db_manager", None))  # type: ignore[attr-defined]

    def guarded(credential_id: str) -> bool:
        secret = client.portal.call(store.secret, "test_org", credential_id)  # type: ignore[union-attr]
        return bool(secret and secret.public_endpoint_only)

    keys = f"/v1/teams/{team_id}/credentials"
    body = {
        "provider": "openai",
        "api_key": "invented-team-key",
        "api_base": "https://one.example.com/v1",
    }
    by_lead = client.post(keys, json=body, headers=lead).json()["id"]
    by_admin = client.post(keys, json={**body, "label": "admins"}, headers=admin).json()["id"]
    assert guarded(by_lead) and not guarded(by_admin)
