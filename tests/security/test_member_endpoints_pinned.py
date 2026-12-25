"""A member's endpoint that answers public once and internal afterwards is never connected to."""

from __future__ import annotations

import asyncio
import socket
from collections.abc import AsyncIterator
from types import SimpleNamespace
from typing import Any

import httpx
import httpx2
import pytest
from agent_core.tools import safe_http
from agent_core.tools.safe_http import pin_public, public_endpoint, resolve_public_target
from api.services.model_credentials import (
    CredentialChanges,
    ModelCredentialStore,
    NewCredential,
)
from llm_gateway.gateway import LiteLLMGateway

from specifications.interfaces.llm import (
    BYOKCredentials,
    ChatMessage,
    ModelRequest,
)

HOST = "rebind.majordome.test"


class _Internal:
    """A loopback service standing in for one only the API can reach."""

    def __init__(self) -> None:
        self.connections = 0
        self.port = 0

    async def handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self.connections += 1
        await reader.read(65536)
        writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\n{}")
        await writer.drain()
        writer.close()


@pytest.fixture
async def internal() -> AsyncIterator[_Internal]:
    service = _Internal()
    server = await asyncio.start_server(service.handle, "127.0.0.1", 0)
    service.port = server.sockets[0].getsockname()[1]
    async with server:
        yield service


@pytest.fixture
async def rebinding(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The name answers a public address the first time and loopback ever after."""
    answers: list[str] = []
    loop = asyncio.get_running_loop()
    real = loop.getaddrinfo

    async def getaddrinfo(host: Any, port: Any, **kwargs: Any) -> Any:
        if host not in (HOST, HOST.encode()):
            return await real(host, port, **kwargs)
        answers.append("93.184.216.34" if not answers else "127.0.0.1")
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (answers[-1], int(port or 0)))]

    blocking = socket.getaddrinfo

    def blocking_getaddrinfo(host: Any, port: Any, *args: Any, **kwargs: Any) -> Any:
        if host not in (HOST, HOST.encode()):
            return blocking(host, port, *args, **kwargs)
        answers.append("93.184.216.34" if not answers else "127.0.0.1")
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (answers[-1], int(port or 0)))]

    monkeypatch.setattr(loop, "getaddrinfo", getaddrinfo)
    monkeypatch.setattr(socket, "getaddrinfo", blocking_getaddrinfo)
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY"):
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name.lower(), raising=False)
    monkeypatch.delenv(safe_http.ALLOW_PRIVATE_ENV, raising=False)
    return answers


@pytest.mark.parametrize("library", [httpx, httpx2])
async def test_a_pinned_client_never_connects_to_the_second_answer(
    library: Any, internal: _Internal, rebinding: list[str]
) -> None:
    url = f"http://{HOST}:{internal.port}/mcp"
    await resolve_public_target(url)  # the check made before connecting: public

    async with pin_public(library.AsyncClient(timeout=5)) as client:
        with pytest.raises(library.ConnectError, match="non-public"):
            await client.get(url)

    assert internal.connections == 0 and rebinding == ["93.184.216.34", "127.0.0.1"]


async def _call(model: str, api_base: str | None = None) -> str:
    """One whole model call, its stream read to the end; its error."""
    gateway = LiteLLMGateway(endpoint_guard=public_endpoint)
    request = ModelRequest(
        model=model,
        messages=[ChatMessage(role="user", content="hi")],
        temperature=None,
        credentials=BYOKCredentials(
            provider=model.split("/")[0],
            api_key="sk-invented-not-a-key",
            api_base=api_base,
            public_endpoint_only=api_base is not None,
        ),
    )
    async with asyncio.timeout(60):
        return "".join([chunk.error or "" async for chunk in gateway.chat_stream(request)])


async def _call_members_endpoint(port: int, model: str = "openai/gpt-4o-mini") -> str:
    return await _call(model, f"http://{HOST}:{port}/v1")


# Variables that give this URL no proxy: the library connects to the endpoint itself.
@pytest.mark.parametrize(
    "proxies",
    [{}, {"NO_PROXY": "localhost"}, {"HTTPS_PROXY": "http://proxy.majordome.test:3128"}],
    ids=["none", "no_proxy_only", "a_proxy_for_https_only"],
)
async def test_a_model_call_to_a_members_endpoint_never_reaches_the_second_answer(
    proxies: dict[str, str],
    internal: _Internal,
    rebinding: list[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for name, value in proxies.items():
        monkeypatch.setenv(name, value)

    assert await _call_members_endpoint(internal.port)

    assert internal.connections == 0
    assert len(rebinding) > 1, "the call was attempted, and refused as it connected"


@pytest.mark.parametrize(
    "model",
    [
        # Connect at the first read of the stream, after the call has returned.
        "gemini/gemini-2.0-flash",
        "text-completion-openai/gpt-3.5-turbo-instruct",
        # Called with a blocking client, in a thread or at the first read.
        "petals/x",
        "nlp_cloud/x",
        "oobabooga/x",
        "maritalk/x",
        # aiohttp.
        "anthropic/claude-3-5-haiku-latest",
    ],
)
async def test_no_way_a_provider_connects_reaches_the_second_answer(
    model: str, internal: _Internal, rebinding: list[str]
) -> None:
    assert await _call_members_endpoint(internal.port, model)

    assert internal.connections == 0
    assert len(rebinding) > 1, "the call was attempted, and refused as it connected"


async def test_a_url_in_a_models_name_is_no_way_to_an_internal_service(
    internal: _Internal, rebinding: list[str]
) -> None:
    model = "oobabooga/http://{}:" + str(internal.port)

    assert "public address" in await _call(model.format("127.0.0.1"))
    assert await _call(model.format(HOST))

    assert internal.connections == 0 and len(rebinding) > 1


async def test_the_guard_ends_with_each_read_of_the_stream(
    internal: _Internal, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Between two chunks the reader's own connections (a store, a tool) go where they like."""

    async def chunks() -> AsyncIterator[Any]:
        for text in ("one", "two"):
            with pytest.raises(OSError, match="non-public"):
                socket.create_connection(("127.0.0.1", internal.port))
            delta = SimpleNamespace(content=text)
            yield SimpleNamespace(choices=[SimpleNamespace(delta=delta, finish_reason=None)])

    async def acompletion(**kwargs: Any) -> Any:
        return chunks()

    monkeypatch.setattr("litellm.acompletion", acompletion)
    gateway = LiteLLMGateway(endpoint_guard=public_endpoint)
    request = ModelRequest(
        model="openai/x",
        messages=[ChatMessage(role="user", content="hi")],
        credentials=BYOKCredentials(
            "openai", "sk-invented-not-a-key", "http://93.184.216.34/v1", public_endpoint_only=True
        ),
    )
    read = []
    async for chunk in gateway.chat_stream(request):
        assert not chunk.error
        read.append(chunk.text_delta)
        socket.create_connection(("127.0.0.1", internal.port)).close()

    assert [text for text in read if text] == ["one", "two"]


async def test_a_model_call_that_goes_through_a_proxy_still_reaches_it(
    internal: _Internal, rebinding: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    # The proxy is on the internal network, as a proxy usually is.
    monkeypatch.setenv("HTTP_PROXY", f"http://127.0.0.1:{internal.port}")

    # The stand-in proxy answers no completion.
    assert "non-public" not in await _call_members_endpoint(9)
    assert internal.connections >= 1 and rebinding == ["93.184.216.34"]

    through_proxy = internal.connections
    async with public_endpoint("http://93.184.216.34/v1"):  # a blocking client, likewise
        assert (await asyncio.to_thread(httpx.get, f"http://{HOST}:9/v1")).text == "{}"
    assert internal.connections == through_proxy + 1


async def test_whose_endpoint_a_key_names_decides_whether_it_may_be_internal() -> None:
    store = ModelCredentialStore(None)

    async def public_only(owner_kind: Any, **extra: Any) -> bool:
        created = await store.create(
            "org_pin",
            NewCredential(
                owner_kind=owner_kind,
                owner_user_id="u" if owner_kind == "member" else None,
                team_id="t" if owner_kind == "team" else None,
                provider="openai",
                api_key="sk-invented-not-a-key",
                api_base="http://models.internal/v1",
                **extra,
            ),
        )
        secret = await store.secret("org_pin", created.id)
        assert secret is not None
        return secret.public_endpoint_only

    assert not await public_only("org")
    assert await public_only("member")
    assert await public_only("team"), "a team administrator, or a key from before this record"
    assert not await public_only("team", api_base_set_by="admin")

    team = (await store.list("org_pin", owner_kind="team", team_id="t"))[0]
    changes = CredentialChanges(
        api_base="http://other.internal/v1", api_key="sk-invented-again", api_base_set_by="member"
    )
    await store.update("org_pin", team.id, changes)
    secret = await store.secret("org_pin", team.id)
    assert secret is not None and secret.public_endpoint_only, "a new address is vetted anew"
