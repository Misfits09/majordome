"""A member connects their own Slack account through Slack's OAuth.

The approval comes back only to the member and the browser that started it, is kept only for the
organization's workspace, links the Slack user (adopting the direct messages their guest
started) and stores the token sealed; disconnecting revokes and forgets it.
"""

from __future__ import annotations

import os
import uuid
from collections.abc import AsyncIterator, Callable, Iterator
from typing import Any, ClassVar
from urllib.parse import parse_qs, urlparse

import pytest
from api.auth.session_manager import SESSION_COOKIE_NAME, create_session_token
from api.db.models import OrganizationModel, SessionModel, UserCredentialModel, UserModel
from api.db.session import DatabaseSessionManager
from api.main import app
from api.services import slack_connection
from api.services.credentials import get_user_credential
from api.services.slack_bots import OAuthClient, SlackBotRecord, SlackBotStore, SlackTokens
from api.services.slack_connection import (
    SLACK_CONNECT_COOKIE,
    SlackConnectError,
    SlackGrant,
    disconnect,
    member_slack_token,
    save_connection,
)
from api.services.slack_link import find_member, reset_memory_workspaces, slack_guest_id
from fastapi.testclient import TestClient
from sqlalchemy import select

from specifications.interfaces.session import SessionRecord, SessionSource

ORG = "org_a"
ADMIN_URL = os.getenv("ADMIN_DATABASE_URL", "")


class _Slack:
    """Slack's Web API as the connection uses it; records every call."""

    calls: ClassVar[list[tuple[str, dict[str, Any]]]] = []
    team: ClassVar[str] = "T1"

    def __init__(self, token: str = "", timeout: int = 10) -> None:
        self.token = token

    async def oauth_v2_access(self, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(("oauth.v2.access", kwargs))
        return {
            "ok": True,
            "team": {"id": self.team},
            "authed_user": {"id": "U1", "access_token": "xoxp-u1", "scope": "search:read"},
        }

    async def auth_revoke(self) -> dict[str, Any]:
        self.calls.append(("auth.revoke", {"token": self.token}))
        return {"ok": True}


@pytest.fixture
def stack(monkeypatch: pytest.MonkeyPatch) -> Iterator[SlackBotStore]:
    import asyncio

    monkeypatch.delenv("DEV_AUTH_BYPASS", raising=False)
    monkeypatch.delenv("MAJORDOME_TRUST_PROXY_HEADERS", raising=False)
    monkeypatch.setenv("MAJORDOME_PUBLIC_URL", "https://majordome.example.com")
    reset_memory_workspaces()
    _Slack.calls, _Slack.team = [], "T1"
    monkeypatch.setattr(slack_connection, "AsyncWebClient", _Slack)
    store = SlackBotStore(None)
    bot = asyncio.run(
        store.create(
            SlackBotRecord(id="", org_id=ORG, name="Rocky", team_id="T1"),
            SlackTokens("xoxb-1", "xapp-1"),
        )
    )
    asyncio.run(store.set_oauth_client(ORG, bot.id, OAuthClient("123.456", "shh")))
    monkeypatch.setattr(app.state, "slack_bot_store", store, raising=False)
    monkeypatch.setattr(app.state, "db_manager", None, raising=False)
    yield store


def _client(user: str = "alice", roles: tuple[str, ...] = ("developer",)) -> TestClient:
    client = TestClient(app, follow_redirects=False)
    client.cookies.set(
        SESSION_COOKIE_NAME, create_session_token(user_id=user, org_id=ORG, roles=list(roles))
    )
    return client


def _start(client: TestClient, return_to: str = "/chat/s1") -> dict[str, list[str]]:
    started = client.post("/v1/slack/connect/start", params={"return_to": return_to})
    assert started.status_code == 200, started.text
    return parse_qs(urlparse(started.json()["authorization_url"]).query)


def test_connecting_asks_slack_for_reads_in_the_bots_workspace(stack: SlackBotStore) -> None:
    query = _start(_client())

    assert query["client_id"] == ["123.456"] and query["team"] == ["T1"]
    assert query["redirect_uri"] == ["https://majordome.example.com/v1/slack/connect/callback"]
    scopes = set(query["user_scope"][0].split(","))
    assert "search:read" in scopes and "groups:history" in scopes
    # Reads only, and never the member's direct messages or a way to post as them.
    assert not {s for s in scopes if s.startswith(("im:", "mpim:", "chat:"))}

    assert _client(roles=("viewer",)).post("/v1/slack/connect/start").status_code == 403


def test_without_an_oauth_client_the_member_is_told_who_sets_it_up(stack: SlackBotStore) -> None:
    import asyncio

    bot = asyncio.run(stack.list(ORG))[0]
    asyncio.run(stack.set_oauth_client(ORG, bot.id, None))
    refused = _client().post("/v1/slack/connect/start")
    assert refused.status_code == 409 and "administrator" in refused.json()["detail"]
    assert _client().get("/v1/slack/connection").json()["available"] is False


def test_an_approval_finishes_only_for_the_member_and_browser_that_started_it(
    stack: SlackBotStore,
) -> None:
    alice = _client()
    state = _start(alice)["state"][0]
    cookie = alice.cookies.get(SLACK_CONNECT_COOKIE)
    assert cookie

    # A link sent to someone else: their browser never started it.
    bob = _client("bob")
    forged = bob.get("/v1/slack/connect/callback", params={"state": state, "code": "c"})
    assert "slack=failed" in forged.headers["location"]
    # Even carrying Alice's cookie, it is Bob who is signed in.
    bob.cookies.set(SLACK_CONNECT_COOKIE, cookie, path="/v1/slack/connect")
    stolen = bob.get("/v1/slack/connect/callback", params={"state": state, "code": "c"})
    assert "someone+else" in stolen.headers["location"]
    # Alice's own second browser, which started a connection of its own.
    laptop = _client()
    _start(laptop)
    elsewhere = laptop.get("/v1/slack/connect/callback", params={"state": state, "code": "c"})
    assert "another+browser" in elsewhere.headers["location"]
    assert _Slack.calls == [], "the code is never exchanged for anyone but who started it"


def test_an_account_of_another_workspace_is_not_kept(stack: SlackBotStore) -> None:
    alice = _client()
    state = _start(alice, "/chat/s1")["state"][0]
    _Slack.team = "T_OTHER"

    back = alice.get("/v1/slack/connect/callback", params={"state": state, "code": "c"})

    location = back.headers["location"]
    assert location.startswith("/chat/s1?") and "slack=failed" in location
    assert [name for name, _ in _Slack.calls] == ["oauth.v2.access"]
    assert _client().get("/v1/slack/connection").json()["connected"] is False


def test_the_page_to_return_to_stays_on_this_site(stack: SlackBotStore) -> None:
    alice = _client()
    state = _start(alice, "https://evil.example/phish")["state"][0]
    back = alice.get(
        "/v1/slack/connect/callback", params={"state": state, "error": "access_denied"}
    )
    assert back.headers["location"].startswith("/settings/slack?slack=failed")


def test_a_guests_dm_is_opened_by_connecting_as_its_slack_user(
    stack: SlackBotStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    guest = slack_guest_id("T1", "U1")

    class _Sessions:
        async def get_session(self, session_id: str, **_options: Any) -> SessionRecord | None:
            if session_id != "dm":
                return None
            return SessionRecord(
                session_id="dm",
                tenant_org_id=ORG,
                tenant_user_id=guest,
                title="t",
                source=SessionSource.SLACK,
                metadata={"slack_is_dm": True},
            )

    async def guest_of(_db: Any, _org: str, member: str) -> tuple[str, str] | None:
        return ("T1", "U1") if member == guest else None

    monkeypatch.setattr(slack_connection, "slack_guest_of", guest_of)
    monkeypatch.setattr(app.state, "session_store", _Sessions(), raising=False)
    ask = _client().get
    assert ask("/v1/slack/session-owner", params={"session_id": "dm"}).json() == {
        "connect_required": True,
        "slack_user_id": "U1",
    }
    assert not ask("/v1/slack/session-owner", params={"session_id": "nope"}).json()[
        "connect_required"
    ]


# -- with PostgreSQL -------------------------------------------------------------------------


@pytest.fixture
async def admin_manager(require_database: Callable[[Exception, str], None]) -> AsyncIterator[Any]:
    if not ADMIN_URL:
        pytest.skip("ADMIN_DATABASE_URL not configured")
    manager = DatabaseSessionManager(ADMIN_URL)
    try:
        await manager.create_tables()
    except Exception as err:
        require_database(err, ADMIN_URL)
    yield manager
    await manager.close()


@pytest.mark.asyncio
async def test_connecting_links_adopts_and_seals_and_disconnecting_forgets(
    admin_manager: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    tag = uuid.uuid4().hex[:8]
    org, alice, guest = f"sc_org_{tag}", f"alice_{tag}", slack_guest_id(f"T_{tag}", "U1")
    _Slack.calls = []
    monkeypatch.setattr(slack_connection, "AsyncWebClient", _Slack)
    async with admin_manager.session() as session:
        session.add(OrganizationModel(id=org, name=org, slug=org.replace("_", "-")))
        await session.flush()
        for member in (alice, guest):
            session.add(UserModel(id=member, org_id=org, email=f"{member}@x.io", name=member))
        await session.flush()
        session.add(SessionModel(id=f"dm_{tag}", org_id=org, user_id=guest, title="dm"))
    from api.services.memberships import ensure_membership

    async with admin_manager.session() as session:
        await ensure_membership(session, alice, org, "developer")
    bot = SlackBotRecord(id="bot1", org_id=org, name="Rocky", team_id=f"T_{tag}")
    grant = SlackGrant("U1", f"T_{tag}", "xoxp-secret", ("search:read",))

    assert await save_connection(admin_manager, org, alice, bot, grant) == 1

    assert await find_member(admin_manager, "U1", org) == (alice, org)
    assert await member_slack_token(admin_manager, org, alice) == "xoxp-secret"
    async with admin_manager.session() as session:
        stored = (
            await session.execute(
                select(UserCredentialModel.encrypted_secret).where(
                    UserCredentialModel.user_id == alice
                )
            )
        ).scalar_one()
        owner = (await session.get(SessionModel, f"dm_{tag}")).user_id
    assert "xoxp-secret" not in stored, "sealed at rest"
    assert owner == alice, "the direct messages her guest started are hers"
    with pytest.raises(SlackConnectError, match="another Slack user"):
        await save_connection(
            admin_manager, org, alice, bot, grant.__class__("U2", f"T_{tag}", "x", ())
        )

    assert await disconnect(admin_manager, org, alice)
    assert ("auth.revoke", {"token": "xoxp-secret"}) in _Slack.calls
    assert await get_user_credential(admin_manager, alice, "slack", org) is None
    assert await find_member(admin_manager, "U1", org) is None
