"""Mattermost through the listener the API starts: a local WebSocket and a fake REST server, the
real turn engine. What a restart or a dropped connection must not lose."""

from __future__ import annotations

import asyncio
import json
import os
import time
import uuid
from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest
import websockets
from api.bootstrap.chat import ChatBridges, start_chat_bridges
from api.db.models import OrganizationModel, UserModel, WebhookDeliveryModel
from api.db.session import DatabaseSessionManager
from api.db.store import PostgresSessionStore
from api.main import app
from api.services import chat_links
from api.services.trigger_intake import forget_old_deliveries
from chat_bridges import bridge as bridge_module
from sqlalchemy import update

from tests.integration.test_teams_end_to_end import _Core
from tests.turn_harness import ScriptedModel

TEST_DATABASE_URL = os.getenv("TEST_DATABASE_URL")


class _Mattermost:
    def __init__(self) -> None:
        # Its own organization, channel and post ids: a database outlives the test.
        suffix = uuid.uuid4().hex[:8]
        self.org = f"org-mm-{suffix}"
        self.member = f"member-{suffix}"
        self.channel = f"town{suffix}"
        self._post_prefix = f"post{suffix}-"
        model = ScriptedModel(script=[("git_push", {})], final_text="Published it.")
        self.core = _Core(model)
        self.bridges: ChatBridges | None = None
        self.sockets: list[websockets.ServerConnection] = []
        self.said: list[str] = []
        self.posted: list[dict[str, Any]] = []
        self.url = ""
        self._ids = iter(range(1, 1000))

    def rest(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path.removeprefix("/api/v4")
        if path == "/users/me":
            return httpx.Response(200, json={"id": "bot", "username": "majordome"})
        if path == "/users/me/teams":
            return httpx.Response(200, json=[{"id": "team"}])
        if path == "/users/me/teams/team/channels":
            last = max((p["create_at"] for p in self.posted), default=0)
            channel = {"id": self.channel, "type": "O", "last_post_at": last}
            return httpx.Response(200, json=[channel])
        if path == f"/channels/{self.channel}/posts":
            return httpx.Response(200, json={"posts": {p["id"]: p for p in self.posted}})
        if path.endswith("/thread"):
            return httpx.Response(200, json={"posts": {p["id"]: p for p in self.posted}})
        if path == "/users/ids":
            ids = json.loads(request.content)
            return httpx.Response(200, json=[{"id": i, "username": i} for i in ids])
        if path == f"/channels/{self.channel}":
            return httpx.Response(200, json={"id": self.channel, "type": "O"})
        if path.startswith("/users/"):
            return httpx.Response(200, json={"username": path.rsplit("/", 1)[1]})
        body = json.loads(request.content)
        self.said.append(body["message"])
        return httpx.Response(201, json={"id": f"bot-{next(self._ids)}"})

    def post(self, user: str, message: str, root: str = "", **props: str) -> dict[str, Any]:
        post = {
            "id": f"{self._post_prefix}{next(self._ids)}",
            "user_id": user,
            "channel_id": self.channel,
            "root_id": root,
            "message": message,
            "create_at": int(time.time() * 1000),
            "props": props,
        }
        self.posted.append(post)
        return post

    async def say(self, user: str, message: str, root: str = "", **props: str) -> str:
        post = self.post(user, message, root, **props)
        data = {"post": json.dumps(post), "channel_type": "O", "sender_name": f"@{user}"}
        await self.sockets[-1].send(json.dumps({"event": "posted", "data": data}))
        return str(post["id"])

    async def connected(self, count: int) -> None:
        for _ in range(400):
            if len(self.sockets) >= count:
                return
            await asyncio.sleep(0.01)
        raise AssertionError("the bot did not connect")

    async def sees(self, text: str, times: int = 1) -> None:
        for _ in range(400):
            if sum(text in message for message in self.said) >= times:
                return
            await asyncio.sleep(0.01)
        raise AssertionError(f"{text!r} not {times} times among {self.said}")

    async def start(self) -> None:
        """A process of the API: it knows only what the stores hold."""
        connections = len(self.sockets)
        self.bridges = start_chat_bridges(app, self.core)  # type: ignore[arg-type]
        assert self.bridges.mattermost is not None
        self.bridges.mattermost.platform._client = httpx.AsyncClient(  # type: ignore[attr-defined]
            base_url=f"{self.url}/api/v4", transport=httpx.MockTransport(self.rest)
        )
        await self.connected(connections + 1)


async def _on_postgres(side: _Mattermost) -> DatabaseSessionManager:
    """The same bot over PostgreSQL: its sessions, links and taken messages in tables."""
    assert TEST_DATABASE_URL is not None
    db = DatabaseSessionManager(TEST_DATABASE_URL)
    now = int(time.time())
    async with db.session(tenant_org_id=side.org) as session:
        session.add(OrganizationModel(id=side.org, name=side.org, slug=side.org, created_at=now))
        await session.flush()
        session.add(
            UserModel(
                id=side.member,
                org_id=side.org,
                email=f"{side.member}@example.invalid",
                name="Ada",
                role="member",
                created_at=now,
            )
        )
    side.core.db_manager = db
    side.core.session_store = PostgresSessionStore(db)
    return db


@pytest.fixture(
    params=[
        "memory",
        pytest.param(
            "postgres",
            marks=pytest.mark.skipif(not TEST_DATABASE_URL, reason="needs PostgreSQL"),
        ),
    ]
)
async def server(
    monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest
) -> AsyncIterator[_Mattermost]:
    """The fake Mattermost, before any process of the API connected to it."""
    side = _Mattermost()
    db = await _on_postgres(side) if request.param == "postgres" else None

    async def hold(socket: websockets.ServerConnection) -> None:
        side.sockets.append(socket)
        await socket.wait_closed()

    async with websockets.serve(hold, "127.0.0.1", 0) as server:
        side.url = f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}"
        monkeypatch.setenv("MATTERMOST_URL", side.url)
        monkeypatch.setenv("MATTERMOST_BOT_TOKEN", "test-token")
        monkeypatch.setenv("CHAT_BRIDGE_ORG_ID", side.org)
        for other in ("TEAMS_APP_ID", "DISCORD_BOT_TOKEN"):
            monkeypatch.delenv(other, raising=False)
        before = getattr(app.state, "chat_bridges", None)
        yield side
        assert side.bridges is not None
        await side.bridges.stop()
        app.state.chat_bridges = before
    if db is not None:
        await db.close()


@pytest.fixture
async def mattermost(server: _Mattermost) -> _Mattermost:
    await server.start()
    return server


@pytest.mark.skipif(not TEST_DATABASE_URL, reason="needs PostgreSQL")
@pytest.mark.parametrize("server", ["postgres"], indirect=True)
async def test_an_upgrade_answers_nothing_twice_and_later_restarts_miss_nothing(
    server: _Mattermost,
) -> None:
    # Answered a moment ago by the release before, which kept no trace of it.
    server.post("grace", "@majordome ship it")
    await server.start()
    await asyncio.sleep(0.3)
    assert server.said == []

    # Days later: the daily retention ran, and the process restarts.
    assert server.bridges is not None
    await server.bridges.stop()
    server.posted.clear()
    admin = DatabaseSessionManager(os.environ["ADMIN_DATABASE_URL"])
    async with admin.session() as session:
        await session.execute(
            update(WebhookDeliveryModel)
            .where(WebhookDeliveryModel.org_id == server.org)
            .values(created_at=int(time.time()) - 3 * 24 * 3600)
        )
    await forget_old_deliveries(admin)
    await admin.close()
    server.post("grace", "@majordome are you there?")
    await server.start()
    await server.sees("Published it.")


async def test_a_thread_is_still_followed_after_a_restart_and_bots_are_not_answered(
    mattermost: _Mattermost, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The turn that waits for its approval is checked on, again and again, and found running.
    monkeypatch.setattr(bridge_module, "QUIET_CHECK_SECONDS", 0.02)
    db = mattermost.core.db_manager
    code, _ = await chat_links.issue_code(db, mattermost.org, mattermost.member)
    await chat_links.link_with_code(db, mattermost.org, "mattermost", "ada", "ada", code)
    root = await mattermost.say("ada", "@majordome ship it")
    await mattermost.sees("Approval needed")

    assert mattermost.bridges is not None
    await mattermost.bridges.stop()
    await mattermost.start()

    await mattermost.say("ci-bot", "approve", root, from_bot="true")
    await mattermost.say("hook", "what now?", root, from_webhook="true")
    await asyncio.sleep(0.2)
    assert mattermost.core.git_engine.published == []
    assert not any("Published it." in text for text in mattermost.said)
    # No mention: the thread is the bot's because its session says so.
    await mattermost.say("ada", "approve", root)
    await mattermost.sees("Published it.")
    assert len(mattermost.core.git_engine.published) == 1
    assert not any("lost track" in text for text in mattermost.said)


async def test_what_was_posted_while_the_socket_was_down_is_answered(
    mattermost: _Mattermost,
) -> None:
    await mattermost.say("bob", "@majordome hello")
    await mattermost.sees("Published it.")
    await mattermost.sockets[-1].close()
    await asyncio.sleep(0.05)  # A later millisecond than the last post heard.
    mattermost.post("grace", "@majordome are you there?")
    await mattermost.connected(2)
    await mattermost.sees("Published it.", times=2)
    await asyncio.sleep(0.2)
    # The first message is in what the server returns again: it was taken already.
    assert len(await mattermost.core.session_store.list_sessions(mattermost.org)) == 2
    assert sum(text == "Working on it…" for text in mattermost.said) == 2


async def test_a_mention_in_the_middle_of_a_thread_reads_what_came_before(
    mattermost: _Mattermost,
) -> None:
    opener = mattermost.post("grace", "the refund total is off by one cent")
    mattermost.post("bob", "it is the rounding in refund.py", opener["id"])
    mattermost.post("ci-bot", "test_refund failed", opener["id"], from_bot="true")
    await mattermost.say("ada", "@majordome fix this", opener["id"])
    await mattermost.sees("Published it.")
    read = str(mattermost.core.model.requests[0])
    for said in ("off by one cent", "rounding in refund.py", "test_refund failed", "[grace]"):
        assert said in read
