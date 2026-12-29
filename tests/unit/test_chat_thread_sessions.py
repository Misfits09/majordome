"""Sessions bound to a chat thread: readable by the organization from their link, listed for
those who take part, sharing that survives the database, authors by name, readable titles."""

from __future__ import annotations

import itertools
from dataclasses import replace
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
from agent_core.orchestrator import AsyncReActOrchestrator
from agent_core.tools.registry import ToolRegistry
from api.auth.access import _check_session_access
from api.bootstrap.chat import _Callbacks
from api.db.store import _with_sharing
from api.events import AsyncIOEventBus
from api.routers.session_participants import guest_platform
from api.services.title import generate_session_title, placeholder_title
from api.store import InMemorySessionStore
from chat_bridges.bridge import ChatBridge
from chat_bridges.discord import DiscordPlatform
from chat_bridges.mattermost import MattermostPlatform
from fastapi import HTTPException
from fastapi.testclient import TestClient
from slack_assistant.assistant import _Admitted, _new_session_record, _participants
from slack_assistant.policy import SlackOrgPolicy

from specifications.interfaces.chat import ChatMember, IncomingChatMessage, ThreadMessage
from specifications.interfaces.llm import ChatMessage
from specifications.interfaces.session import SessionRecord, SessionSource
from tests.slack_harness import make_slack
from tests.turn_harness import ScriptedModel

MEMBER = {"X-Tenant-Org-Id": "thread_org", "X-Tenant-User-Id": "grace", "X-User-Role": "member"}


def _record(**metadata: Any) -> SessionRecord:
    return SessionRecord(
        session_id="slack_C1_1_0", tenant_org_id="thread_org", tenant_user_id="slack:T1",
        title="t", source=SessionSource.SLACK, metadata=dict(metadata),
    )  # fmt: skip


def test_a_shared_record_keeps_its_sharing_in_the_database() -> None:
    record = _record()
    record.is_shared, record.collaborators = True, ["a", "a", "b"]
    stored = _with_sharing(record)
    assert stored["is_shared"] is True and stored["collaborators"] == ["a", "b"]


def test_a_thread_session_is_readable_from_its_link_but_not_writable() -> None:
    record = _record(public_thread=True)
    _check_session_access(record, "someone", ["member"])
    with pytest.raises(HTTPException):
        _check_session_access(record, "someone", ["member"], require_write=True)
    with pytest.raises(HTTPException):
        _check_session_access(_record(), "someone", ["member"])
    record.collaborators = ["someone"]
    _check_session_access(record, "someone", ["member"], require_write=True)


def _readable(record: SessionRecord) -> bool:
    try:
        _check_session_access(record, "someone", ["member"])
    except HTTPException:
        return False
    return True


def test_a_thread_marked_before_visibility_was_checked_is_its_participants_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    older = _record(link_access=True)
    assert not _readable(older)
    monkeypatch.setenv("MAJORDOME_CHAT_LINK_ACCESS", "threads")
    assert _readable(older) and not _readable(_record(link_access=False))


_CHANNELS: dict[str, dict[str, Any] | None] = {
    "public": {"is_channel": True, "is_private": False},
    "private": {"is_channel": True, "is_private": True},
    "group_dm": {"is_channel": False, "is_mpim": True, "is_private": True},
    "unreadable": None,
}


@pytest.mark.parametrize("kind", _CHANNELS)
async def test_only_a_public_channels_thread_is_readable_by_a_stranger(kind: str) -> None:
    store = InMemorySessionStore()
    model = ScriptedModel()
    orchestrator = AsyncReActOrchestrator(gateway=model, registry=ToolRegistry(session_id="s"))
    assistant = make_slack(orchestrator, session_store=store)
    info = _CHANNELS[kind]
    answers = AsyncMock(return_value={"ok": True, "channel": info})
    if info is None:
        answers.side_effect = RuntimeError("channel_not_found")
    assistant.app.client.conversations_info = answers

    async def ask(ts: str) -> SessionRecord:
        await assistant.process_incoming_request(
            channel_id="C1", thread_ts="1.0", raw_text="hi", say_fn=AsyncMock(),
            user_id="U1", message_ts=ts,
        )  # fmt: skip
        (record,) = await store.list_sessions("default_org")
        return record

    assert _readable(await ask("1.0")) is (kind == "public")
    # A channel made private afterwards stops being readable at its next message.
    answers.side_effect, answers.return_value = None, {"channel": _CHANNELS["private"]}
    assert not _readable(await ask("2.0"))


class _Channel:
    """A chat platform whose one channel is what the test says it is."""

    name, max_message_chars, thread_note = "mattermost", 4000, ""

    def __init__(self) -> None:
        self.public = True

    async def is_public(self, conversation_id: str) -> bool:
        return self.public

    def admits_guest(self, message: IncomingChatMessage) -> bool:
        return True

    def address_of(self, conversation_id: str) -> str:
        return ""

    async def thread_before(self, message: IncomingChatMessage) -> list[ThreadMessage]:
        return []

    def permalink(self, message: IncomingChatMessage) -> str | None:
        return None


async def test_a_chat_threads_visibility_follows_its_channel_and_members_take_part() -> None:
    store = InMemorySessionStore()
    core: Any = SimpleNamespace(session_store=store, db_manager=None, event_bus=AsyncIOEventBus())
    callbacks, platform = _Callbacks(core, "thread_org"), _Channel()
    held = replace(
        callbacks.bridge_callbacks(),
        guest=AsyncMock(return_value="mattermost:t:u"),
        hold_message=AsyncMock(return_value=True),
    )
    bridge = ChatBridge(platform, replace(held, member=AsyncMock(return_value=None)))

    posts = itertools.count()

    async def says(member: str | None, public: bool) -> SessionRecord:
        platform.public = public
        bridge.callbacks = replace(
            held,
            member=AsyncMock(return_value=ChatMember(member) if member else None),
        )
        post = f"p{next(posts)}"
        await bridge.handle(IncomingChatMessage("mattermost", "c1", "t1", post, "u", "U", "hi"))
        (record,) = await store.list_sessions("thread_org")
        return record

    opened = await says(None, public=True)
    assert _readable(opened)
    private = await says("grace", public=False)
    assert not _readable(private)
    # A linked member who wrote in the private thread is a participant: they read and write it.
    _check_session_access(private, "grace", ["member"], require_write=True)


@pytest.mark.parametrize(
    ("channel", "expected"),
    [
        ({"type": 0, "guild_id": "g"}, True),
        ({"type": 0, "guild_id": "g", "permission_overwrites": [
            {"id": "g", "deny": "1024", "allow": "0"}]}, False),
        ({"type": 11, "parent_id": "hidden"}, False),
        ({"type": 12, "parent_id": "open"}, False),
        ({"type": 1}, False),
    ],
)  # fmt: skip
async def test_discord_says_public_only_for_what_everyone_may_view(
    channel: dict[str, Any], expected: bool
) -> None:
    hidden = {
        "type": 0,
        "guild_id": "g",
        "permission_overwrites": [{"id": "g", "deny": "1024", "allow": "0"}],
    }

    def answer(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/roles"):
            return httpx.Response(200, json=[{"id": "g", "permissions": "1024"}])
        return httpx.Response(200, json=hidden if path.endswith("/hidden") else channel)

    client = httpx.AsyncClient(
        transport=httpx.MockTransport(answer), base_url="https://discord.test/api"
    )
    assert await DiscordPlatform("t", client=client).is_public("c") is expected


@pytest.mark.parametrize(("status", "kind", "expected"), [(200, "O", True), (200, "P", False),
                         (200, "G", False), (403, "O", False)])  # fmt: skip
async def test_mattermost_says_public_only_for_an_open_channel(
    status: int, kind: str, expected: bool
) -> None:
    client = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _: httpx.Response(status, json={"type": kind})),
        base_url="https://chat.test/api/v4",
    )
    assert await MattermostPlatform("https://chat.test", "t", client).is_public("c") is expected


def _admitted(**overrides: Any) -> _Admitted:
    base = _Admitted(
        prompt="p", title_text="fix it", failure_scope="T1", is_dm=False, session_user_id="slack:T1",
        session_org_id="thread_org", majordome_user_id="grace", org_policy=SlackOrgPolicy(),
        workspace_org="thread_org", majordome_org_id="thread_org", linked=True,
    )  # fmt: skip
    return replace(base, **overrides)


def test_a_linked_member_who_writes_in_a_public_thread_becomes_a_collaborator() -> None:
    record = _new_session_record("s", _admitted(), "C1", "1.0", "U1")
    assert record.metadata["link_access"] is True and not record.is_shared
    assert record.collaborators == ["grace"]
    assert _participants(_admitted(linked=False)) == []
    assert _participants(_admitted(majordome_org_id="other")) == []
    dm = _new_session_record("s", _admitted(is_dm=True, session_user_id="grace"), "D1", "1.0", "U1")
    assert dm.metadata["link_access"] is False and dm.collaborators == []


def test_a_thread_session_is_in_the_list_of_participants_only(client: TestClient) -> None:
    store = client.app.state.session_store  # type: ignore[attr-defined]
    record = _record(public_thread=True)
    record.session_id = f"slack_C9_{uuid4().hex[:8]}"
    client.portal.call(store.create_session, record)
    listed = {s["session_id"] for s in client.get("/v1/sessions", headers=MEMBER).json()}
    assert record.session_id not in listed
    assert client.get(f"/v1/sessions/{record.session_id}", headers=MEMBER).status_code == 200

    def join(r: SessionRecord) -> None:
        r.collaborators = ["grace"]
        r.metadata = {**r.metadata, "collaborators": ["grace"]}

    client.portal.call(store.mutate_session, record.session_id, "thread_org", join)
    listed = {s["session_id"] for s in client.get("/v1/sessions", headers=MEMBER).json()}
    assert record.session_id in listed


def test_participants_name_members_and_mark_guests(client: TestClient) -> None:
    record = _record(public_thread=True)
    record.session_id = f"slack_C8_{uuid4().hex[:8]}"
    record.conversation_history = [
        ChatMessage(role="user", content="[Speaker: Ada] hi", author_user_id="slack:T1:U1"),
        ChatMessage(role="user", content="hello", author_user_id="grace"),
    ]
    store = client.app.state.session_store  # type: ignore[attr-defined]
    client.portal.call(store.create_session, record)
    body = client.get(f"/v1/sessions/{record.session_id}/participants", headers=MEMBER).json()
    by_id = {p["user_id"]: p for p in body["participants"]}
    assert by_id["slack:T1:U1"]["guest_of"] == "slack" and by_id["grace"]["guest_of"] is None
    assert record.tenant_user_id not in by_id
    assert guest_platform("teams:t:u") == "teams" and guest_platform("ada") is None


@pytest.mark.parametrize(
    "prompt, title",
    [
        (
            "[Speaker: Ada (<@U1>)] <@U9> can you fix the flaky login test in CI? It fails.",
            "Can you fix the flaky login test",
        ),
        ("Look at https://x.example/a and explain", "Look at and explain"),
        ("```py\nx = 1\n``` why is this slow", "Why is this slow"),
        ("/review", None),
    ],
)
def test_a_placeholder_title_is_the_first_sentence_without_noise(
    prompt: str, title: str | None
) -> None:
    assert placeholder_title(prompt) == title


async def test_the_ai_title_reads_the_latest_request_too(monkeypatch: pytest.MonkeyPatch) -> None:
    import api.services.title as title_module

    captured: dict[str, Any] = {}

    async def structured(gateway: Any, request: Any, schema: Any) -> Any:
        captured["request"] = request
        return schema(title="Add rate limits to export API")

    monkeypatch.setattr(title_module, "generate_structured", structured)
    conversation = [
        ChatMessage(role="user", content="[Speaker: Ada] hello"),
        ChatMessage(role="assistant", content="Hi, what do you need?"),
        ChatMessage(role="user", content="[Speaker: Ada] add rate limits to the export API"),
    ]
    title = await generate_session_title(gateway=object(), model="m", conversation=conversation)  # type: ignore[arg-type]
    sent = captured["request"].messages[1].content
    assert title == "Add rate limits to export API"
    assert "Latest request:\nadd rate limits to the export API" in sent and "[Speaker" not in sent


def test_a_message_stored_without_its_author_is_the_owners(client: TestClient) -> None:
    record = _record(public_thread=True)
    record.session_id = f"web_{uuid4().hex[:8]}"
    record.conversation_history = [
        ChatMessage(role="user", content="an instruction from before attribution"),
        ChatMessage(role="user", content="[Speaker: Ada] from a thread"),
        ChatMessage(role="user", content="a follow-up", author_user_id="grace"),
    ]
    store = client.app.state.session_store  # type: ignore[attr-defined]
    client.portal.call(store.create_session, record)

    body = client.get(f"/v1/sessions/{record.session_id}/participants", headers=MEMBER).json()

    assert [p["user_id"] for p in body["participants"]] == [record.tenant_user_id, "grace"]
