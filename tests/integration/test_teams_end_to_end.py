"""Microsoft Teams, end to end: signed activities reach the API's endpoint, the real turn engine
runs (scripted model, fake sandbox), and what the person sees is what the Bot Connector is sent."""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import AsyncIterator
from typing import Any

import httpx
import jwt
import pytest
from agent_core.orchestrator import AsyncReActOrchestrator
from agent_core.tools.registry import ToolRegistry
from api.bootstrap.chat import start_chat_bridges
from api.events import AsyncIOEventBus
from api.main import app
from api.services import chat_links
from api.services.compaction import InMemoryCompactionStore
from api.services.metrics import GlobalConcurrencyGate, SessionWriteLocks
from api.services.transcript import InMemoryTranscriptStore
from api.store import InMemorySessionStore
from chat_bridges import teams
from cryptography.hazmat.primitives.asymmetric import rsa
from httpx import ASGITransport, AsyncClient
from sandbox_driver.fake_driver import FakeSandboxDriver

from specifications.interfaces.git import PublishResult, PublishSpec
from tests.turn_harness import ScriptedModel

ORG = "org-teams"
APP_ID = "teams-app"
SERVICE = "https://smba.trafficmanager.net/emea"
KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)


class _Engine:
    """Records who would have published."""

    def __init__(self) -> None:
        self.forges: dict[str, Any] = {}
        self.published: list[PublishSpec] = []

    async def publish_branch(self, session_id: str, spec: PublishSpec) -> PublishResult:
        self.published.append(spec)
        return PublishResult("acme/api", "feat/x", "abc123def4567", "git_push", commits=1)

    async def get_github_access_token(self, **_: Any) -> str | None:
        return None


class _Core:
    """The services the bridges use, in memory."""

    db_manager = None
    attachment_service = None
    cluster_dsn = None

    def __init__(self, model: ScriptedModel) -> None:
        self.session_store = InMemorySessionStore()
        self.event_bus = AsyncIOEventBus()
        self.sandbox_driver = FakeSandboxDriver()
        self.git_engine = _Engine()
        self.tool_registry = ToolRegistry(driver=self.sandbox_driver, session_id="")
        self.tool_registry.bind_git_engine(self.git_engine)
        self.orchestrator = AsyncReActOrchestrator(
            gateway=model,
            registry=self.tool_registry,
            transcript_store=InMemoryTranscriptStore(),
            compaction_store=InMemoryCompactionStore(),
        )
        self.concurrency_gate = GlobalConcurrencyGate(4)
        self.session_locks = SessionWriteLocks(8)


class _Teams:
    """Microsoft's side: its keys, its token endpoint, and the conversation."""

    def __init__(self, core: _Core, tenant: str) -> None:
        self.core = core
        self.tenant = tenant
        self.messages: dict[str, str] = {}
        self._ids = iter(range(1, 1000))

    def handler(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == teams.OPENID_CONFIG:
            return httpx.Response(200, json={"jwks_uri": "https://login.example/keys"})
        if url == "https://login.example/keys":
            public = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(KEY.public_key()))
            return httpx.Response(200, json={"keys": [{**public, "kid": "k1", "use": "sig"}]})
        if url.startswith("https://login.microsoftonline.com/"):
            # Microsoft knows a bot only in the tenant it was registered in.
            if f"/{self.tenant}/" not in url:
                return httpx.Response(400, json={"error": "unauthorized_client"})
            return httpx.Response(200, json={"access_token": "connector", "expires_in": 3600})
        assert request.headers["authorization"] == "Bearer connector"
        text = json.loads(request.content)["text"]
        if request.method == "PUT":
            self.messages[url.rsplit("/", 1)[1]] = text
            return httpx.Response(200, json={})
        made = f"bot-{next(self._ids)}"
        self.messages[made] = text
        return httpx.Response(201, json={"id": made})

    async def say(
        self, text: str, *, user: str = "ada", chat: str = "personal", audience: str = APP_ID
    ) -> int:
        claims = {"iss": teams.ISSUER, "aud": audience, "exp": time.time() + 60}
        token = jwt.encode(claims, KEY, algorithm="RS256", headers={"kid": "k1"})
        number = next(self._ids)
        activity = {
            "type": "message",
            "id": f"act-{number}",
            "serviceUrl": SERVICE,
            "text": text,
            "from": {"aadObjectId": user, "name": user.title()},
            "conversation": {"id": f"conv-{chat}", "conversationType": chat, "tenantId": "t"},
            **({"replyToId": "root"} if chat == "channel" else {}),
        }
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post(
                "/v1/chat/teams/messages",
                json=activity,
                headers={"Authorization": f"Bearer {token}"},
            )
        return response.status_code

    async def sees(self, text: str) -> None:
        for _ in range(400):
            if any(text in message for message in self.messages.values()):
                return
            await asyncio.sleep(0.01)
        raise AssertionError(f"{text!r} not among {list(self.messages.values())}")


@pytest.fixture(params=["", "contoso-tenant"], ids=["multi-tenant bot", "single-tenant bot"])
async def conversation(
    monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest
) -> AsyncIterator[_Teams]:
    monkeypatch.setenv("TEAMS_APP_ID", APP_ID)
    monkeypatch.setenv("TEAMS_APP_PASSWORD", "secret")
    monkeypatch.setenv("TEAMS_TENANT_ID", request.param)
    monkeypatch.setenv("CHAT_BRIDGE_ORG_ID", ORG)
    for other in ("MATTERMOST_URL", "DISCORD_BOT_TOKEN"):
        monkeypatch.delenv(other, raising=False)
    core = _Core(ScriptedModel(script=[("git_push", {})], final_text="Published it."))
    side = _Teams(core, request.param or "botframework.com")
    before = getattr(app.state, "chat_bridges", None)
    bridges = start_chat_bridges(app, core)  # type: ignore[arg-type]
    assert bridges.teams is not None
    bridges.teams.platform._client = httpx.AsyncClient(  # type: ignore[attr-defined]
        transport=httpx.MockTransport(side.handler)
    )
    yield side
    await bridges.stop()
    app.state.chat_bridges = before


async def _link(side: _Teams, member: str = "member-ada") -> None:
    code, _ = await chat_links.issue_code(None, ORG, member)
    await side.say(f"connect {code}")
    await side.sees("Linked.")


async def test_a_guest_gets_an_answer_and_publishes_nothing(conversation: _Teams) -> None:
    assert await conversation.say("ship it", audience="another-app") == 401
    assert await conversation.say("ship it", chat="channel") == 202
    await conversation.sees("Published it.")  # the model's words: the push itself was refused
    assert conversation.core.git_engine.published == []


async def test_a_linked_person_publishes_from_a_channel_after_approving(
    conversation: _Teams,
) -> None:
    await _link(conversation)
    await conversation.say("ship it", chat="channel")
    await conversation.sees("Approval needed")
    await conversation.say("approve", user="mallory", chat="channel")
    await asyncio.sleep(0.1)
    assert conversation.core.git_engine.published == []
    await conversation.say("approve", chat="channel")
    await conversation.sees("Published it.")
    assert len(conversation.core.git_engine.published) == 1


async def test_a_personal_chat_is_one_session_where_approve_finds_its_question(
    conversation: _Teams,
) -> None:
    """Each Teams message has its own id and no thread: the answer opened a session of its own."""
    await _link(conversation)
    store = conversation.core.session_store
    await conversation.say("hello")
    await conversation.sees("Published it.")
    (first,) = await store.list_sessions(ORG, "member-ada")
    await conversation.say("and now?")
    for _ in range(200):
        record = await store.get_session(first.session_id)
        asked = [m for m in record.conversation_history if m.role == "user"] if record else []
        if len(asked) == 2:
            break
        await asyncio.sleep(0.01)
    assert len(asked) == 2
    assert len(await store.list_sessions(ORG, "member-ada")) == 1
