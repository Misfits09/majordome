"""A chat thread hears how the work ends, whoever or whatever started the turn that ends it.

The real bridge, follower, turn engine and waits; the model is scripted and the platform records
what it was asked to post.
"""

from __future__ import annotations

import asyncio
import time
import uuid
from collections.abc import AsyncIterator
from types import SimpleNamespace
from typing import Any

import pytest
from agent_core.orchestrator import AsyncReActOrchestrator
from agent_core.tools.registry import ToolRegistry
from api.bootstrap.chat import ChatBridges, _Callbacks, _follow_sessions
from api.db.store import ResumableTurn
from api.events import AsyncIOEventBus
from api.services import chat_links
from api.services.audit import AuditService
from api.services.metrics import GlobalConcurrencyGate, SessionWriteLocks
from api.store import InMemorySessionStore
from api.turns.tasks import resume_claimed_turn, run_guarded_turn, start_turn_on_session
from chat_bridges import ChatBridge
from chat_bridges.teams import TeamsPlatform
from sandbox_driver.fake_driver import FakeSandboxDriver

from specifications.interfaces.chat import IncomingChatMessage, ThreadMessage
from specifications.interfaces.events import EventType
from tests.turn_harness import ScriptedModel


class _Platform:
    name = "mattermost"
    max_message_chars = 4000
    thread_note = ""

    def __init__(self) -> None:
        self.posts: dict[str, str] = {}

    def address_of(self, conversation_id: str) -> str:
        return ""

    def restore_address(self, conversation_id: str, address: str) -> None:
        return None

    def admits_guest(self, message: IncomingChatMessage) -> bool:
        return True

    async def is_public(self, conversation_id: str) -> bool:
        return True

    async def thread_before(self, message: IncomingChatMessage) -> list[ThreadMessage]:
        return []

    def permalink(self, message: IncomingChatMessage) -> str | None:
        return None

    async def reply(self, conversation_id: str, thread_id: str, text: str) -> str:
        assert (conversation_id, thread_id) == ("c1", "t1")
        self.posts[post_id := f"m{len(self.posts)}"] = text
        return post_id

    async def edit(self, conversation_id: str, message_id: str, text: str) -> None:
        self.posts[message_id] = text


class _Chat:
    def __init__(self) -> None:
        self.org = f"org_chat_{uuid.uuid4().hex[:8]}"
        self.model, self.platform = ScriptedModel(), _Platform()
        driver = FakeSandboxDriver()
        registry = ToolRegistry(driver=driver, session_id="chat")
        self.core: Any = SimpleNamespace(
            db_manager=None,
            session_store=InMemorySessionStore(),
            event_bus=AsyncIOEventBus(),
            orchestrator=AsyncReActOrchestrator(gateway=self.model, registry=registry),
            sandbox_driver=driver,
            tool_registry=registry,
            git_engine=None,
            attachment_service=None,
            concurrency_gate=GlobalConcurrencyGate(4),
            session_locks=SessionWriteLocks(16),
            cluster_dsn=None,
        )
        bridges = ChatBridges()
        bridges.org_id = self.org
        self.callbacks = _Callbacks(self.core, self.org)
        bridges.mattermost = ChatBridge(self.platform, self.callbacks.bridge_callbacks())
        self.bridge = bridges.mattermost
        self.follower = asyncio.create_task(_follow_sessions(self.core, bridges))

    async def says(self, text: str, user: str = "ada") -> None:
        await self.bridge.handle(
            IncomingChatMessage("mattermost", "c1", "t1", uuid.uuid4().hex[:6], user, user, text)
        )

    async def posted(self, text: str, seconds: float = 5.0) -> str:
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            if found := next((p for p in self.platform.posts.values() if text in p), None):
                return found
            await asyncio.sleep(0.02)
        raise AssertionError(f"{text!r} was never posted: {list(self.platform.posts.values())}")


@pytest.fixture
async def chat() -> AsyncIterator[_Chat]:
    chat = _Chat()
    await asyncio.sleep(0)
    yield chat
    chat.follower.cancel()


async def test_the_answer_after_a_wait_reaches_the_thread(chat: _Chat) -> None:
    chat.model.steps = [("call", "wait_for", {"target": "time", "identifier": "1"})]
    chat.model.final_text = "CI is green, all done."

    await chat.says("ship it")

    assert "Paused" in next(iter(chat.platform.posts.values())), "not 'Done.' while it waits"
    await chat.posted("CI is green, all done.")
    posts = list(chat.platform.posts.values())
    assert sum("all done" in post for post in posts) == 1, posts


async def test_stop_cancels_what_a_paused_session_would_resume(chat: _Chat) -> None:
    chat.model.steps = [("call", "wait_for", {"target": "time", "identifier": "1"})]
    chat.model.final_text = "I carried on."
    await chat.says("ship it")

    await chat.says("stop", user="eve")
    assert any("nothing running" in p for p in chat.platform.posts.values()), "not hers to stop"
    await chat.says("stop")
    await chat.posted("I will not carry on")
    await asyncio.sleep(1.5)

    assert not any("I carried on." in p for p in chat.platform.posts.values())


async def test_the_last_asker_stops_what_an_event_started(chat: _Chat) -> None:
    """A guest opened the thread, so the event's turn is not the member's who asked last."""
    code, _ = await chat_links.issue_code(None, chat.org, "member-ada")
    await chat_links.link_with_code(None, chat.org, "mattermost", "ada", "ada", code)
    chat.model.final_text = "Pushed."
    await chat.says("hello", user="bob")
    await chat.says("ship it")
    (session,) = await chat.core.session_store.list_sessions(chat.org)
    chat.model.steps = [("call", "wait_for", {"target": "time", "identifier": "2"})]
    chat.model.final_text = "I carried on."
    app: Any = SimpleNamespace(state=SimpleNamespace(**vars(chat.core)))
    await start_turn_on_session(app, chat.org, session.session_id, "CI failed.")
    await chat.posted("Paused")

    await chat.says("stop", user="eve")
    assert any("nothing running" in p for p in chat.platform.posts.values()), "not hers to stop"
    await chat.says("stop")
    await chat.posted("I will not carry on")
    await asyncio.sleep(2.2)

    assert not any("I carried on." in p for p in chat.platform.posts.values())


@pytest.mark.parametrize("asker", ["linked", "guest"])
async def test_work_resumed_after_a_restart_keeps_the_rights_of_who_asked(
    chat: _Chat, asker: str
) -> None:
    """The thread is the guest's: resumed under the owner's limits, a push its linked requester
    may approve was refused as an unknown person's."""
    if asker == "linked":
        code, _ = await chat_links.issue_code(None, chat.org, "member-ada")
        await chat_links.link_with_code(None, chat.org, "mattermost", "ada", "ada", code)
    chat.model.final_text = "Looked at it."
    await chat.says("ship it")
    (session,) = await chat.core.session_store.list_sessions(chat.org)
    chat.model.steps = [("call", "git_push", {"branch": "feat/x"})]
    chat.model.final_text = "Carried on."

    app: Any = SimpleNamespace(state=SimpleNamespace(**vars(chat.core)))
    turn = ResumableTurn(
        trace_id="t", session_id=session.session_id, org_id=chat.org, resume_attempt=0
    )
    await resume_claimed_turn(app, turn)

    if asker == "linked":
        await chat.posted("Approval needed")
        await chat.says("reject")
    await chat.posted("Carried on.")
    asked = any("Approval needed" in p for p in chat.platform.posts.values())
    assert asked == (asker == "linked")


async def test_a_question_is_answered_in_ones_own_words(chat: _Chat) -> None:
    question = {"question": "Which region?", "options": ["EU", "US"]}
    chat.model.steps = [("call", "ask_question", question)]
    chat.model.final_text = "Deploying to Asia."

    asking = asyncio.create_task(chat.says("deploy"))
    await chat.posted("Which region?")
    await chat.says("7")
    await chat.posted("a number from 1 to 2")
    await chat.says("Asia, please")
    await asking

    await chat.posted("Deploying to Asia.")
    posts = list(chat.platform.posts.values())
    asked = next(i for i, post in enumerate(posts) if "Which region?" in post)
    assert "Deploying to Asia." in posts[-1] and asked < len(posts) - 1, "below the question"
    read = " ".join(m.content or "" for r in chat.model.requests for m in r.messages)
    assert "Asia, please" in read, "the agent got the words, not a choice"


async def test_an_approval_in_the_thread_is_audited_with_who_gave_it(
    chat: _Chat, monkeypatch: pytest.MonkeyPatch
) -> None:
    recorded: list[dict[str, Any]] = []

    async def record(_self: Any, **fields: Any) -> None:
        recorded.append(fields)

    monkeypatch.setattr(AuditService, "record_approval_decision", record)
    asked = {"action_type": "deploy", "description": "To production", "risk_level": "high"}
    chat.model.steps = [("call", "request_approval", asked)]

    asking = asyncio.create_task(chat.says("deploy"))
    await chat.posted("Approval needed")
    await chat.says("approve")
    await asking

    assert [(r["approved"], r["approved_by"], r["risk_level"]) for r in recorded] == [
        (True, "mattermost:ada", "high")
    ]


@pytest.mark.parametrize("linked", [True, False])
async def test_a_web_members_approval_is_not_the_last_chat_requesters(
    chat: _Chat, linked: bool
) -> None:
    """Eve asked in the thread; Ada carries on from the web app and her turn needs a yes."""
    if linked:
        code, _ = await chat_links.issue_code(None, chat.org, "member-ada")
        await chat_links.link_with_code(None, chat.org, "mattermost", "ada", "ada", code)
    chat.model.final_text = "Looked at it."
    await chat.says("look", user="eve")
    (session,) = await chat.core.session_store.list_sessions(chat.org)
    asked = {"action_type": "deploy", "description": "To production", "risk_level": "high"}
    chat.model.steps = [("call", "request_approval", asked)]
    chat.model.final_text = "Carried on."

    turn = asyncio.create_task(
        run_guarded_turn(
            session_id=session.session_id,
            prompt="deploy",
            orchestrator=chat.core.orchestrator,
            event_bus=chat.core.event_bus,
            driver=chat.core.sandbox_driver,
            registry=chat.core.tool_registry,
            store=chat.core.session_store,
            author_user_id="member-ada",
        )
    )
    await chat.posted("Approval needed" if linked else "in the Majordome session")
    await asyncio.wait_for(chat.says("approve", user="eve"), 5)
    await asyncio.sleep(0.2)
    assert not turn.done(), "Eve does not approve what Ada asked"
    if linked:
        await asyncio.wait_for(chat.says("approve", user="ada"), 5)
    else:
        assert not any("Reply **approve**" in p for p in chat.platform.posts.values())
        await chat.core.orchestrator.cancel_turn(session.session_id)
    await asyncio.wait_for(turn, 5)


async def test_a_guests_message_during_a_members_turn_is_answered_under_the_guests_limits(
    chat: _Chat,
) -> None:
    chat.model.final_text = "Looked at it."
    await chat.says("look", user="eve")
    (session,) = await chat.core.session_store.list_sessions(chat.org)
    asked = {"question": "Which region?", "options": ["EU", "US"]}
    push = ("call", "git_push", {"branch": "feat/x"})
    chat.model.steps = [("call", "ask_question", asked), ("text", "Ada is done."), push]
    chat.model.final_text = "Carried on."
    turn = asyncio.create_task(
        run_guarded_turn(
            session_id=session.session_id,
            prompt="tidy up",
            orchestrator=chat.core.orchestrator,
            event_bus=chat.core.event_bus,
            driver=chat.core.sandbox_driver,
            registry=chat.core.tool_registry,
            store=chat.core.session_store,
            author_user_id="member-ada",
        )
    )
    await chat.posted("This work waits for a question")

    await chat.says("now push your branch", user="eve")
    await chat.posted("may do more than you may here")
    await chat.core.orchestrator.cancel_turn(session.session_id)
    await asyncio.wait_for(turn, 5)
    chat.model.step_index = 2
    await chat.posted("Carried on.")

    pushes = [
        str(e.payload.get("result") or e.payload.get("output"))
        for e in chat.core.event_bus.replay_since(session.session_id, 0)[0]
        if e.event_type is EventType.TOOL_COMPLETED and e.payload.get("name") == "git_push"
    ]
    assert pushes and all("not permitted" in p or "not available" in p for p in pushes), pushes


def test_teams_keeps_where_to_answer_for_a_later_process() -> None:
    """Teams' reply address comes with each message: a restart used to lose it."""
    url = "https://smba.trafficmanager.net/emea"
    first, second = TeamsPlatform("app", "secret"), TeamsPlatform("app", "secret")
    first.message_of({"type": "message", "serviceUrl": url, "conversation": {"id": "19:x"}})

    second.restore_address("19:x", first.address_of("19:x"))
    second.restore_address("19:y", "https://evil.example")

    assert second.address_of("19:x") == url and second.address_of("19:y") == ""
