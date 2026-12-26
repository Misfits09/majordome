"""Teams and Mattermost through one bridge: the turn, its progress, gates and answer reach the
thread; strangers' tokens and unknown Bot Framework hosts are refused."""

from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest
from api.events import AsyncIOEventBus
from api.services.pending_gates import pending_gates
from chat_bridges.bridge import (
    BridgeCallbacks,
    ChatBridge,
    PendingGate,
    _split,
    _Turn,
)
from chat_bridges.discord import DiscordPlatform
from chat_bridges.mattermost import MattermostPlatform
from chat_bridges.teams import TeamsAuthError, TeamsPlatform, service_url_allowed

from specifications.interfaces.agent import PUBLISHING_TOOLS
from specifications.interfaces.chat import ChatMember, IncomingChatMessage
from specifications.interfaces.events import EventType, SessionEvent


class _Platform:
    name = "mattermost"
    max_message_chars = 500
    threads_in_direct = True
    thread_note = ""

    def __init__(self) -> None:
        self.replies: list[str] = []
        self.edits: list[str] = []

    def address_of(self, conversation_id: str) -> str:
        return ""

    def restore_address(self, conversation_id: str, address: str) -> None:
        return None

    def admits_guest(self, message: IncomingChatMessage) -> bool:
        return True

    async def is_public(self, conversation_id: str) -> bool:
        return True

    async def reply(self, conversation_id: str, thread_id: str, text: str) -> str:
        self.replies.append(text)
        return f"m{len(self.replies)}"

    async def edit(self, conversation_id: str, message_id: str, text: str) -> None:
        self.edits.append(text)

    def permalink(self, message: IncomingChatMessage) -> str | None:
        return None


def _message(text: str = "fix the build", user: str = "u1") -> IncomingChatMessage:
    return IncomingChatMessage("mattermost", "c1", "t1", "p1", user, "Ada", text)


def _bridge(script: Any, **overrides: Any) -> tuple[ChatBridge, _Platform, dict[str, Any]]:
    bus = AsyncIOEventBus()
    seen: dict[str, Any] = {"approvals": [], "answers": []}

    async def run_turn(**kwargs: Any) -> None:
        seen["turn"] = kwargs
        await script(bus, kwargs["session_id"])

    async def approve(session_id: str, gate: str, approved: bool, platform: str, user: str) -> None:
        seen["approvals"].append((gate, approved))

    async def answer(session_id: str, gate: str, options: list[str], text: str | None) -> None:
        seen["answers"].append((gate, options, text))

    async def ensure(
        session_id: str, owner: str, title: str, metadata: dict[str, Any], member: str | None
    ) -> str:
        return owner

    async def pending(session_id: str, message: IncomingChatMessage) -> PendingGate | None:
        """What the platform reads from the session's events, on any replica."""
        found = pending_gates(bus.replay_since(session_id, 0)[0])
        if found.approval is None or message.user_id != "u1":
            return None
        return PendingGate("approval", found.approval["action_id"])

    fields: dict[str, Any] = {
        "guest": AsyncMock(return_value="mattermost:t:u1"),
        "member": AsyncMock(return_value=None),
        "link": AsyncMock(return_value=None),
        "discard_code": AsyncMock(),
        "unlink": AsyncMock(),
        "direct_session": AsyncMock(return_value="direct"),
        "pending_gate": pending,
        "asked_here": AsyncMock(return_value=True),
        "stop_turn": AsyncMock(return_value=False),
        "ensure_session": ensure,
        "run_turn": run_turn,
        "hold_message": AsyncMock(return_value=False),
        "submit_approval": approve,
        "submit_answer": answer,
        "stored_answer": AsyncMock(return_value="All fixed."),
        "event_bus": bus,
        "org_id": "org",
        "web_base_url": "https://majordome.example",
    }
    callbacks = BridgeCallbacks(**{**fields, **overrides})
    platform = _Platform()
    return ChatBridge(platform, callbacks), platform, seen


async def _publish(
    bus: AsyncIOEventBus, session_id: str, kind: EventType, payload: dict[str, Any]
) -> None:
    await bus.publish(SessionEvent(session_id=session_id, event_type=kind, payload=payload))


async def test_a_turn_runs_as_the_guest_without_publishing_and_its_answer_replaces_the_placeholder() -> (
    None
):
    async def script(bus: AsyncIOEventBus, session_id: str) -> None:
        await _publish(
            bus, session_id, EventType.TOOL_STARTED, {"name": "bash_exec", "arguments": {}}
        )
        await _publish(
            bus, session_id, EventType.STATUS_CHANGED, {"status": "completed", "final": True}
        )

    bridge, platform, seen = _bridge(script)
    await bridge.handle(_message())
    assert platform.replies[0] == "Working on it…"
    assert "bash exec" in platform.edits[0]
    assert (
        platform.edits[-1].startswith("All fixed.")
        and "majordome.example/chat/" in platform.edits[-1]
    )
    assert seen["turn"]["author_user_id"] == "mattermost:t:u1"
    assert seen["turn"]["overlay"].denied_tools == PUBLISHING_TOOLS
    assert seen["turn"]["prompt"].startswith("[Speaker: Ada]")


@pytest.mark.parametrize("written", ["", "First I will"])
async def test_a_stopped_turn_is_not_answered_with_the_answer_of_an_older_one(written: str) -> None:
    async def script(bus: AsyncIOEventBus, session_id: str) -> None:
        if written:
            await _publish(bus, session_id, EventType.TOKEN, {"delta": written})
        await _publish(
            bus, session_id, EventType.STATUS_CHANGED, {"status": "cancelled", "final": True}
        )

    bridge, platform, _ = _bridge(script)
    await bridge.handle(_message())
    assert platform.edits[-1].startswith(f"{written}\n\nStopped.".strip())
    assert "All fixed." not in platform.edits[-1]


async def test_the_requester_answers_an_approval_in_the_thread() -> None:
    gate_seen = asyncio.Event()

    async def script(bus: AsyncIOEventBus, session_id: str) -> None:
        await _publish(
            bus,
            session_id,
            EventType.APPROVAL_REQUIRED,
            {
                "action_id": "a1",
                "action_type": "bash_exec",
                "command_or_path": "rm -rf build",
                "risk_level": "high",
            },
        )
        gate_seen.set()
        await asyncio.sleep(0.2)
        await _publish(bus, session_id, EventType.STATUS_CHANGED, {"final": True})

    # While the turn runs, another message is queued behind it, as the pipeline does.
    bridge, platform, seen = _bridge(script, hold_message=AsyncMock(side_effect=[False, True]))
    task = asyncio.create_task(bridge.handle(_message()))
    await gate_seen.wait()
    for _ in range(50):  # the bridge renders the gate on its own task
        if any("Approval needed" in r for r in platform.replies):
            break
        await asyncio.sleep(0.001)
    assert any("Approval needed" in r for r in platform.replies)
    await bridge.handle(
        _message("approve", user="intruder")
    )  # someone else: a new request, not an answer
    assert seen["approvals"] == []
    await bridge.handle(_message("approve"))
    await task
    assert seen["approvals"] == [("a1", True)]


async def test_a_failed_turn_never_shows_the_raw_error() -> None:
    async def script(bus: AsyncIOEventBus, session_id: str) -> None:
        await _publish(bus, session_id, EventType.ERROR, {"error": "connect 10.0.0.4 refused"})
        await _publish(bus, session_id, EventType.STATUS_CHANGED, {"final": True})

    bridge, platform, _ = _bridge(script)
    await bridge.handle(_message())
    assert "Something went wrong" in platform.edits[-1] and "10.0.0.4" not in platform.edits[-1]


async def test_a_person_is_rate_limited() -> None:
    async def script(bus: AsyncIOEventBus, session_id: str) -> None:
        await _publish(bus, session_id, EventType.STATUS_CHANGED, {"final": True})

    bridge, platform, _ = _bridge(script)
    bridge._clock = lambda: 100.0
    for _ in range(7):
        await bridge.handle(_message())
    assert platform.replies[-1].startswith("Too many requests")


def test_long_answers_are_split_at_line_ends() -> None:
    parts = _split("a" * 30 + "\n" + "b" * 40, 50)
    assert parts == ["a" * 30, "b" * 40]


def test_mattermost_takes_direct_messages_mentions_and_its_threads_only() -> None:
    platform = MattermostPlatform("https://mm.example", "t", client=AsyncMock())
    platform.bot_user_id, platform.bot_username = "bot", "majordome"

    def event(
        message: str, channel_type: str = "O", root: str = "", user: str = "u1"
    ) -> dict[str, Any]:
        post = {
            "id": "p9",
            "user_id": user,
            "channel_id": "c1",
            "root_id": root,
            "message": message,
        }
        return {
            "event": "posted",
            "data": {"post": json.dumps(post), "channel_type": channel_type, "sender_name": "@ada"},
        }

    never = lambda *_: False  # noqa: E731
    assert platform.message_of(event("hello"), never) is None
    mention = platform.message_of(event("@majordome fix it"), never)
    assert mention is not None and mention.text == "fix it" and mention.thread_id == "p9"
    assert platform.message_of(event("hi", channel_type="D"), never) is not None
    assert platform.message_of(event("more", root="r1"), lambda c, r: r == "r1") is not None
    assert platform.message_of(event("@majordome loop", user="bot"), never) is None


def test_teams_replies_only_to_bot_framework_hosts() -> None:
    assert service_url_allowed("https://smba.trafficmanager.net/emea/")
    assert not service_url_allowed("https://evil.example/botframework.com")
    assert not service_url_allowed("http://smba.trafficmanager.net/")
    platform = TeamsPlatform("app", "secret", client=AsyncMock())
    activity = {
        "type": "message",
        "serviceUrl": "https://evil.example/",
        "conversation": {"id": "c"},
    }
    assert platform.message_of(activity) is None
    good = {**activity, "serviceUrl": "https://smba.trafficmanager.net/emea/", "id": "a1", "text": "<at>Majordome</at> help",
            "entities": [{"type": "mention", "text": "<at>Majordome</at>"}], "from": {"aadObjectId": "u", "name": "Ada"}}  # fmt: skip
    message = platform.message_of(good)
    assert message is not None and message.text == "help" and message.thread_id == "a1"


async def test_teams_refuses_a_request_without_a_valid_token() -> None:
    platform = TeamsPlatform("app", "secret", client=AsyncMock())
    with pytest.raises(TeamsAuthError):
        await platform.verify(None)
    with pytest.raises(TeamsAuthError):
        await platform.verify("Bearer not-a-jwt")


def test_the_teams_endpoint_is_off_without_configuration(client: Any) -> None:
    assert client.post("/v1/chat/teams/messages", json={}).status_code == 404


async def _finished(bus: AsyncIOEventBus, session_id: str) -> None:
    await _publish(bus, session_id, EventType.STATUS_CHANGED, {"final": True})


@pytest.mark.parametrize(
    ("member", "direct", "denied", "gated", "publishes_as"),
    [
        (None, False, PUBLISHING_TOOLS, frozenset(), None),
        (ChatMember("ada", may_publish=False), False, PUBLISHING_TOOLS, frozenset(), None),
        (ChatMember("ada"), False, frozenset(), PUBLISHING_TOOLS, "ada"),
        (ChatMember("ada"), True, frozenset(), frozenset(), None),
    ],
    ids=["guest", "read-only member", "member in a channel", "member's own chat"],
)
async def test_what_a_turn_may_publish_follows_who_asked_and_where(
    member: ChatMember | None,
    direct: bool,
    denied: frozenset[str],
    gated: frozenset[str],
    publishes_as: str | None,
) -> None:
    bridge, _, seen = _bridge(_finished, member=AsyncMock(return_value=member))
    await bridge.handle(replace(_message(), direct=direct))
    overlay = seen["turn"]["overlay"]
    assert (overlay.denied_tools, overlay.gated_tools) == (denied, gated)
    assert overlay.publish_as_user_id == publishes_as
    assert overlay.forge_writes is (not denied)


async def test_codes_cannot_be_guessed_at_speed() -> None:
    link = AsyncMock(return_value="no")
    bridge, platform, _ = _bridge(_finished, link=link)
    bridge._clock = lambda: 100.0
    for i in range(20):
        await bridge.handle(replace(_message(f"connect GUESS-{i}"), direct=True))
    assert link.await_count == 6 and platform.replies[-1].startswith("Too many requests")


def test_two_threads_of_one_long_conversation_are_two_sessions() -> None:
    """Teams' conversation ids alone fill the 64 characters a session id may have."""
    bridge, _, _ = _bridge(_finished)
    long = replace(_message(), conversation_id="19:" + "a" * 90)
    ids = {bridge.session_id_of(replace(long, thread_id=thread)) for thread in ("1", "2")}
    assert len(ids) == 2 and all(len(i) <= 64 for i in ids)


async def test_discord_never_pings_and_admits_only_the_listed_servers() -> None:
    sent: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(json.loads(request.content))
        return httpx.Response(200, json={"id": "5"})

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="https://d.example")
    platform = DiscordPlatform("t", guild_ids=frozenset({"ours"}), client=client)
    await platform.reply("dm", "", "@everyone look")
    assert sent == [{"content": "@everyone look", "allowed_mentions": {"parse": []}}]

    asked = replace(_message(), platform="discord", tenant_id="ours")
    assert platform.admits_guest(asked)
    assert not platform.admits_guest(replace(asked, tenant_id="public"))
    assert not platform.admits_guest(replace(asked, tenant_id="", direct=True))


async def test_a_discord_thread_is_named_after_the_request_and_says_how_to_answer() -> None:
    """Every thread was called "Majordome", and "approve" typed plainly in one never arrived:
    Discord only sends the bot what mentions it or replies to it."""
    sent: list[tuple[str, dict[str, Any]]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, json={"id": "general", "type": 0})
        sent.append((request.url.path, json.loads(request.content)))
        return httpx.Response(200, json={"id": "5"})

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="https://d.example")
    platform = DiscordPlatform("t", client=client)
    platform.bot_user_id = "9"
    asked = await platform.message_of(
        {
            "id": "77",
            "guild_id": "g",
            "channel_id": "general",
            "content": "<@9> fix the\nflaky test " + "x" * 200,
            "mentions": [{"id": "9"}],
            "author": {"id": "1", "username": "ada"},
        }
    )
    assert asked is not None
    bridge = ChatBridge(platform, AsyncMock())
    question = {"question_text": "Which region?", "options": ["EU"]}
    await bridge._ask(_Turn(asked, "s", placeholder=""), question)

    (opened, thread), (_, post) = sent
    assert opened.endswith("/messages/77/threads")
    assert thread["name"].startswith("fix the flaky test x") and len(thread["name"]) == 80
    assert "*Reply*" in post["content"] and "mention me" in post["content"]


async def test_only_a_message_that_is_nothing_but_a_decision_decides() -> None:
    long_call = "git push origin " + "x" * 600
    asked, done = asyncio.Event(), asyncio.Event()

    async def script(bus: AsyncIOEventBus, session_id: str) -> None:
        await _publish(
            bus,
            session_id,
            EventType.APPROVAL_REQUIRED,
            {
                "action_id": "a1",
                "action_type": "git_push",
                "command_or_path": long_call,
                "risk_level": "high",
            },
        )
        asked.set()
        await done.wait()
        await _publish(bus, session_id, EventType.STATUS_CHANGED, {"final": True})

    bridge, platform, seen = _bridge(script, hold_message=AsyncMock(return_value=True))
    bridge._admit = lambda user_id: True  # type: ignore[method-assign]
    bridge.callbacks.hold_message.side_effect = [False, *[True] * 20]  # type: ignore[attr-defined]
    task = asyncio.create_task(bridge.handle(_message()))
    await asked.wait()
    for _ in range(50):
        if any("Approval needed" in r for r in platform.replies):
            break
        await asyncio.sleep(0.001)

    for text in (
        "ok but what does this push exactly?",
        "yes?",
        "ok, wait, don't",
        "ok",
        "no problem, go ahead",
        "approve it if the tests pass",
    ):
        await bridge.handle(_message(text))
    assert seen["approvals"] == []
    await bridge.handle(_message(" Approve. "))
    done.set()
    await task

    assert seen["approvals"] == [("a1", True)]
    shown = next(r for r in platform.replies if "Approval needed" in r)
    assert f"of {len(long_call)} characters" in shown
    assert f"https://majordome.example/chat/{bridge.session_id_of(_message())}" in shown
