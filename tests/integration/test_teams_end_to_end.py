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
from api.models import AgentPersonaModel
from api.services import chat_links
from api.services.compaction import InMemoryCompactionStore
from api.services.metrics import GlobalConcurrencyGate, SessionWriteLocks
from api.services.personas import save_persona
from api.services.transcript import InMemoryTranscriptStore
from api.store import InMemorySessionStore
from chat_bridges import bridge as bridge_module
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
        self.model = model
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
        # Statuses the connector answers with next, before it works again.
        self.failures: list[int] = []
        self.kids = ["k1"]
        self.key_fetches = 0
        # The tenant people write from, unless a message says otherwise.
        self.home = "t"

    def handler(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == teams.OPENID_CONFIG:
            return httpx.Response(200, json={"jwks_uri": "https://login.example/keys"})
        if url == "https://login.example/keys":
            public = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(KEY.public_key()))
            self.key_fetches += 1
            keys = [{**public, "kid": kid, "use": "sig"} for kid in self.kids]
            return httpx.Response(200, json={"keys": keys})
        if url.startswith("https://login.microsoftonline.com/"):
            # Microsoft knows a bot only in the tenant it was registered in.
            if f"/{self.tenant}/" not in url:
                return httpx.Response(400, json={"error": "unauthorized_client"})
            return httpx.Response(200, json={"access_token": "connector", "expires_in": 3600})
        assert request.headers["authorization"] == "Bearer connector"
        if self.failures:
            return httpx.Response(self.failures.pop(0), headers={"Retry-After": "0"}, json={})
        text = json.loads(request.content)["text"]
        if request.method == "PUT":
            self.messages[url.rsplit("/", 1)[1]] = text
            return httpx.Response(200, json={})
        made = f"bot-{next(self._ids)}"
        self.messages[made] = text
        return httpx.Response(201, json={"id": made})

    async def say(
        self,
        text: str,
        *,
        user: str = "ada",
        chat: str = "personal",
        audience: str = APP_ID,
        tenant: str = "",
        number: int = 0,
        claimed_service: str = SERVICE,
        kid: str = "k1",
        extra: dict[str, Any] | None = None,
    ) -> int:
        claims = {"iss": teams.ISSUER, "aud": audience, "exp": time.time() + 60}
        claims["serviceurl"] = claimed_service
        token = jwt.encode(claims, KEY, algorithm="RS256", headers={"kid": kid})
        number = number or next(self._ids)
        activity = {
            "type": "message",
            "id": f"act-{number}",
            "serviceUrl": SERVICE,
            "text": text,
            "from": {"aadObjectId": user, "name": user.title()},
            "conversation": {
                "id": f"conv-{chat}",
                "conversationType": chat,
                "tenantId": tenant or self.home,
            },
            **({"replyToId": "root"} if chat == "channel" else {}),
            **(extra or {}),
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
    # A multi-tenant bot works for the tenants its operator lists.
    monkeypatch.setenv("TEAMS_ALLOWED_TENANT_IDS", "" if request.param else "t")
    monkeypatch.setenv("CHAT_BRIDGE_ORG_ID", ORG)
    for other in ("MATTERMOST_URL", "DISCORD_BOT_TOKEN"):
        monkeypatch.delenv(other, raising=False)
    core = _Core(ScriptedModel(script=[("git_push", {})], final_text="Published it."))
    side = _Teams(core, request.param or "botframework.com")
    side.home = request.param or "t"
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


async def _sessions(side: _Teams, owner: str) -> list[str]:
    records = await side.core.session_store.list_sessions(ORG, owner)
    return [record.session_id for record in records]


async def test_a_message_of_another_tenant_starts_nothing(conversation: _Teams) -> None:
    assert await conversation.say("ship it", tenant="someone-elses", chat="channel") == 202
    await asyncio.sleep(0.2)
    assert conversation.messages == {}
    assert await _sessions(conversation, "teams:someone-elses:ada") == []


async def test_a_token_for_another_service_is_refused(conversation: _Teams) -> None:
    other = "https://smba.trafficmanager.net/elsewhere"
    assert await conversation.say("ship it", claimed_service=other) == 401
    assert conversation.messages == {}


async def test_a_message_delivered_twice_is_answered_once(conversation: _Teams) -> None:
    await _link(conversation)
    await conversation.say("hello", number=500)
    await conversation.sees("Published it.")
    before = dict(conversation.messages)
    assert await conversation.say("hello", number=500) == 202
    await asyncio.sleep(0.2)
    assert conversation.messages == before


async def test_the_answer_survives_a_rate_limit_and_a_server_error(
    conversation: _Teams,
) -> None:
    conversation.failures = [429, 502]
    await conversation.say("ship it", chat="channel")
    await conversation.sees("Published it.")


async def test_a_rotated_signing_key_is_fetched_once_and_not_for_every_unknown_key(
    conversation: _Teams, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert await conversation.say("hi", audience="another-app") == 401
    assert conversation.key_fetches == 1
    conversation.kids = ["k1", "k2"]
    assert await conversation.say("hi", kid="k2") == 401  # fetched moments ago
    assert conversation.key_fetches == 1
    monkeypatch.setattr(teams, "KEYS_MIN_REFRESH_SECONDS", 0)
    assert await conversation.say("hi", kid="k2") == 202
    assert conversation.key_fetches == 2


@pytest.mark.parametrize("conversation", [""], indirect=True)
async def test_a_multi_tenant_bot_without_a_list_works_for_linked_people_only(
    conversation: _Teams, monkeypatch: pytest.MonkeyPatch
) -> None:
    bridges = app.state.chat_bridges
    platform = teams.TeamsPlatform(APP_ID, "secret", bridges.teams.platform._client)
    monkeypatch.setattr(bridges.teams, "platform", platform)
    await conversation.say("ship it", tenant="anyones", chat="channel")
    await conversation.sees("only work for linked members")
    assert await _sessions(conversation, "teams:anyones:ada") == []
    await _link(conversation)
    await conversation.say("ship it", tenant="anyones", chat="channel")
    await conversation.sees("Approval needed")


async def test_an_approval_given_long_after_still_gets_its_answer(
    conversation: _Teams, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A quiet turn was taken for a finished one, told "Done." and never answered."""
    monkeypatch.setattr(bridge_module, "QUIET_CHECK_SECONDS", 0.02)
    await _link(conversation)
    await conversation.say("ship it", chat="channel")
    await conversation.sees("Approval needed")
    await asyncio.sleep(0.3)
    assert not any(
        "Done." in text or "lost track" in text for text in conversation.messages.values()
    )
    await conversation.say("approve", chat="channel")
    await conversation.sees("Published it.")


async def test_an_agent_that_guests_were_not_granted_is_refused_in_words(
    conversation: _Teams,
) -> None:
    agent = AgentPersonaModel(
        id="agent-ops", name="Ops", role_title="x", system_prompt="x", model="", scope="org"
    )
    saved = await save_persona(None, ORG, "root", True, agent)
    await conversation.say("hello", chat="channel")
    await conversation.sees("Published it.")
    (record,) = await conversation.core.session_store.list_sessions(
        ORG, f"teams:{conversation.home}:ada"
    )
    await conversation.core.session_store.mutate_session(
        record.session_id, ORG, lambda stored: stored.metadata.update(agent_id=saved.id)
    )
    await conversation.say("hello again", chat="channel")
    await conversation.sees('You do not have access to the agent "Ops"')


async def test_a_group_chat_is_one_session_where_its_asker_approves(
    conversation: _Teams, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A group chat has no threads: each message opened a session of its own."""
    await _link(conversation)
    # The approval comes after the chat's quiet hour: what waits keeps its session.
    monkeypatch.setattr(chat_links, "DIRECT_SESSION_SECONDS", -1)
    await conversation.say("ship it", chat="groupChat")
    await conversation.sees("Approval needed")
    await conversation.say("approve", user="mallory", chat="groupChat")
    await conversation.say("new start over", user="mallory", chat="groupChat")
    await asyncio.sleep(0.2)
    assert conversation.core.git_engine.published == []
    await conversation.say("approve", chat="groupChat")
    await conversation.sees("Published it.")
    assert len(conversation.core.git_engine.published) == 1
    store = conversation.core.session_store
    sessions = await store.list_sessions(ORG, f"teams:{conversation.home}:ada")
    sessions += await store.list_sessions(ORG, f"teams:{conversation.home}:mallory")
    assert len({record.session_id for record in sessions}) == 1


async def test_stop_in_a_group_chat_reaches_the_turn_that_runs(conversation: _Teams) -> None:
    await _link(conversation)
    await conversation.say("ship it", chat="groupChat")
    await conversation.sees("Approval needed")
    await conversation.say("stop", chat="groupChat")
    await conversation.sees("Stopped.")
    assert conversation.core.git_engine.published == []
