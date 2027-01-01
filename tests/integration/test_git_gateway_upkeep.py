"""What the git gateway remembers and holds: credentials that changed, and its limited slots."""

from __future__ import annotations

import asyncio
import socket
import time
import uuid
from collections.abc import AsyncIterator, Callable
from typing import Any

import httpx
import pytest
from api.auth import git_gateway_token
from api.auth.git_gateway_token import GitGatewayGrant
from api.main import app as api_app
from api.routers.git_gateway import router
from api.services import git_gateway as gateway_module
from api.services.credentials import delete_user_credential, store_user_credential
from api.services.git_gateway import GitGateway
from api.services.git_gateway_env import CAPABILITY_HEADER
from api.services.git_gateway_slots import GatewaySlots
from api.store import InMemorySessionStore
from fastapi import FastAPI
from fastapi.testclient import TestClient

from specifications.interfaces.session import SessionRecord

REPOSITORY = "acme/private"
UPLOAD = "git-upload-pack"


def _sent(value: str | None) -> bool:
    return value is not None and value.startswith("Basic ")


class _Forge:
    """Answers every request; ``status`` is what a request with a credential gets."""

    def __init__(self) -> None:
        self.status = 200
        self.with_credential: list[bool] = []
        self.release = asyncio.Event()
        self.release.set()

    async def handler(self, request: httpx.Request) -> httpx.Response:
        self.with_credential.append(_sent(request.headers.get("authorization")))
        await self.release.wait()
        return httpx.Response(self.status, stream=httpx.ByteStream(b"pack"))


@pytest.fixture
async def session() -> AsyncIterator[tuple[InMemorySessionStore, SessionRecord, GitGatewayGrant]]:
    run = uuid.uuid4().hex[:8]
    store = InMemorySessionStore()
    record = SessionRecord(
        session_id=f"s_{run}", tenant_org_id=f"org_{run}", tenant_user_id=f"u_{run}", title="t"
    )
    await store.create_session(record)
    grant = GitGatewayGrant(
        session_id=record.session_id,
        org_id=record.tenant_org_id,
        user_id=record.tenant_user_id,
        expires_at=int(time.time()) + 600,
    )
    yield store, record, grant


def _gateway(store: InMemorySessionStore, forge: _Forge) -> GitGateway:
    return GitGateway(
        db_mgr=None,
        store=store,
        git_engine=None,
        client=httpx.AsyncClient(transport=httpx.MockTransport(forge.handler)),
    )


async def _fetch(gateway: GitGateway, record: SessionRecord, grant: GitGatewayGrant) -> int:
    response, body = await gateway.forward(
        grant, record, REPOSITORY, "GET", "info/refs", f"service={UPLOAD}", {}, None
    )
    assert b"".join([chunk async for chunk in body]) == b"pack"
    return response.status_code


async def test_a_linked_replaced_or_unlinked_account_counts_from_the_next_request(
    session: tuple[InMemorySessionStore, SessionRecord, GitGatewayGrant],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store, record, grant = session
    # Two replicas: the change is made through neither.
    replicas = [(_gateway(store, forge := _Forge()), forge) for _ in range(2)]
    for gateway, _ in replicas:
        monkeypatch.setattr(gateway, "_may_use_credential", _always)

    async def everywhere() -> set[bool]:
        for gateway, _ in replicas:
            await _fetch(gateway, record, grant)
        return {forge.with_credential[-1] for _, forge in replicas}

    assert await everywhere() == {False}
    await store_user_credential(None, grant.user_id, grant.org_id, "github", "invented-1", {})
    assert await everywhere() == {True}
    await delete_user_credential(None, grant.user_id, "github", grant.org_id)
    assert await everywhere() == {False}


async def _always(*_: Any) -> bool:
    return True


@pytest.mark.parametrize("status", [401, 403])
async def test_a_credential_the_forge_refused_is_resolved_again(
    session: tuple[InMemorySessionStore, SessionRecord, GitGatewayGrant],
    monkeypatch: pytest.MonkeyPatch,
    status: int,
) -> None:
    store, record, grant = session
    await store_user_credential(None, grant.user_id, grant.org_id, "github", "invented-1", {})
    forge = _Forge()
    gateway = _gateway(store, forge)
    monkeypatch.setattr(gateway, "_may_use_credential", _always)
    resolved: list[str] = []
    resolve = gateway_module.resolve_session_git_credentials

    async def counted(**kwargs: Any) -> Any:
        resolved.append(kwargs["repo"])
        return await resolve(**kwargs)

    monkeypatch.setattr(gateway_module, "resolve_session_git_credentials", counted)
    await _fetch(gateway, record, grant)
    await _fetch(gateway, record, grant)
    assert len(resolved) == 1
    forge.status = status
    await _fetch(gateway, record, grant)
    await _fetch(gateway, record, grant)
    assert len(resolved) == 2


# --- slots -------------------------------------------------------------------------------------


def _all_free(slots: GatewaySlots) -> bool:
    return not slots._sessions and slots._process._value == slots.per_process


async def test_a_request_cancelled_at_any_step_gives_its_slots_back() -> None:
    for held in (["s"], ["other"]):  # it waits for its session's slot, then for the process's
        slots = GatewaySlots(per_session=1, per_process=1)
        taken = [await slots.acquire(name) for name in held]
        waiting = asyncio.create_task(slots.acquire("s"))
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert not waiting.done()
        waiting.cancel()
        await asyncio.gather(waiting, return_exceptions=True)
        for slot in taken:
            slot.release()
            slot.release()
        assert _all_free(slots)
        (await asyncio.wait_for(slots.acquire("s"), 1)).release()


async def _serve(
    gateway: GitGateway, token: str, receive: Callable[[], Any], send: Callable[[Any], Any]
) -> None:
    app = FastAPI()
    app.include_router(router)
    app.state.git_gateway = gateway
    scope = {
        "type": "http",
        "method": "GET",
        "path": f"/v1/git/{REPOSITORY}/info/refs",
        "raw_path": b"",
        "query_string": f"service={UPLOAD}".encode(),
        "headers": [(CAPABILITY_HEADER.lower().encode(), token.encode())],
        "http_version": "1.1",
        "scheme": "http",
        "server": ("t", 80),
        "client": ("t", 1),
        "root_path": "",
    }
    await app(scope, receive, send)


async def test_a_client_that_left_gives_its_slot_back(
    session: tuple[InMemorySessionStore, SessionRecord, GitGatewayGrant],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store, record, grant = session
    token = git_gateway_token.mint(grant.session_id, grant.org_id, grant.user_id)

    async def receive() -> dict[str, str]:
        await asyncio.Event().wait()
        return {}

    async def refuse(_message: Any) -> None:
        raise OSError("the client is gone")

    async def hang(_message: Any) -> None:
        await asyncio.Event().wait()

    # It left before the first byte of the answer.
    forge = _Forge()
    gateway = _gateway(store, forge)
    with pytest.raises(BaseException):  # noqa: B017 - the server's own way to say it
        await _serve(gateway, token, receive, refuse)
    assert _all_free(gateway.slots)

    # It is cancelled while the forge answers, then while the answer is sent.
    for send in (refuse, hang):
        forge.release.clear() if send is refuse else forge.release.set()
        request = asyncio.create_task(_serve(gateway, token, receive, send))
        for _ in range(50):
            await asyncio.sleep(0.01)
            if gateway.slots._sessions:
                break
        assert gateway.slots._sessions
        request.cancel()
        await asyncio.gather(request, return_exceptions=True)
        assert _all_free(gateway.slots)

    # An audit that fails after the forge answered.
    async def broken(*_: Any, **__: Any) -> None:
        raise RuntimeError("no audit")

    monkeypatch.setattr(gateway, "_audit", broken)
    with pytest.raises(RuntimeError):
        await _fetch(gateway, record, grant)
    assert _all_free(gateway.slots)


def test_the_sandboxes_port_serves_the_gateway_and_nothing_else(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with socket.socket() as spare:
        spare.bind(("127.0.0.1", 0))
        port = spare.getsockname()[1]
    monkeypatch.setenv("MAJORDOME_GIT_LISTENER_PORT", str(port))

    with TestClient(api_app), httpx.Client(base_url=f"http://127.0.0.1:{port}") as sandbox:
        for path in ("/metrics", "/v1/sessions", "/health", "/v1/git"):
            assert sandbox.get(path).status_code == 404, path
        assert sandbox.post("/api/auth/local/login", json={}).status_code == 404
        asked = sandbox.get("/v1/git/acme/app.git/info/refs?service=git-upload-pack")
        assert asked.status_code == 401, asked.text
    with pytest.raises(httpx.ConnectError):
        httpx.get(f"http://127.0.0.1:{port}/metrics")
