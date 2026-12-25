"""Every token the platform signs opens its own door and no other.

They share one secret, and some leave the platform: a git credential is a file in the sandbox, an
OAuth state goes to whoever runs the authorization server. None of them may act as a sign-in.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from typing import Any

import jwt
import pytest
from api.auth import git_gateway_token, oauth_state, preview_token, share_token
from api.auth.session_manager import SESSION_COOKIE_NAME, create_session_token
from api.events import AsyncIOEventBus
from api.main import app
from api.store import InMemorySessionStore
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

SECRET = "one-secret-for-every-token-32-characters-long"

OTHER_TOKENS: dict[str, Callable[[], str]] = {
    "oauth_state": lambda: oauth_state.sign(
        {"user_id": "alice", "sub": "alice", "org_id": "acme", "roles": ["owner"]}
    ),
    "git_gateway": lambda: git_gateway_token.mint("s1", "acme", "alice"),
    "preview": lambda: preview_token.mint("s1", "acme", "alice", 3000)[0],
    "share": lambda: share_token.mint("s1", "acme", "link", 7)[0],
}

READERS: dict[str, Callable[[str], Any]] = {
    "oauth_state": oauth_state.verify,
    "git_gateway": git_gateway_token.verify,
    "preview": preview_token.verify,
    "share": share_token.verify,
}


@pytest.fixture
def deployed(monkeypatch: pytest.MonkeyPatch) -> TestClient:
    """As the Helm chart deploys it: both secrets filled from the same key."""
    for name in ("DEV_AUTH_BYPASS", "MAJORDOME_TRUST_PROXY_HEADERS", "OIDC_JWKS_URL"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("SESSION_SECRET", SECRET)
    monkeypatch.setenv("NEXTAUTH_SECRET", SECRET)
    app.state.session_store = InMemorySessionStore()
    app.state.event_bus = AsyncIOEventBus()
    return TestClient(app)


@pytest.mark.parametrize("kind", OTHER_TOKENS)
def test_no_other_token_signs_anyone_in(deployed: TestClient, kind: str) -> None:
    token = OTHER_TOKENS[kind]()
    cookies = [SESSION_COOKIE_NAME, "next-auth.session-token", "__Secure-next-auth.session-token"]
    ways_in = [{"Cookie": f"{name}={token}"} for name in cookies]
    ways_in.append({"Authorization": f"Bearer {token}"})
    answers = [deployed.get("/v1/sessions", headers=headers).status_code for headers in ways_in]
    assert answers == [401] * len(ways_in)

    with pytest.raises(WebSocketDisconnect) as closed:
        with deployed.websocket_connect(f"/v1/sidebar/ws?token={token}") as ws:
            ws.receive_json()
    assert closed.value.code == 1008


@pytest.mark.parametrize("reader", READERS)
def test_a_reader_refuses_every_other_kind(deployed: TestClient, reader: str) -> None:
    tokens = {kind: make() for kind, make in OTHER_TOKENS.items()}
    tokens["session"] = create_session_token("alice", "acme")
    accepted = []
    for kind, token in tokens.items():
        try:
            READERS[reader](token)
        except ValueError:
            continue
        accepted.append(kind)
    assert accepted == [reader]


def _session_without_purpose(**changes: Any) -> str:
    """As version 0.18 signed them."""
    now = int(time.time())
    claims = {
        "sub": "alice",
        "user_id": "alice",
        "org_id": "acme",
        "email": "alice@acme.example",
        "name": "Alice",
        "roles": ["member"],
        "groups": [],
        "iat": now,
        "exp": now + 3600,
        **changes,
    }
    return jwt.encode(
        {name: value for name, value in claims.items() if value is not None},
        SECRET,
        algorithm="HS256",
    )


def test_people_signed_in_before_the_upgrade_stay_signed_in(deployed: TestClient) -> None:
    deployed.cookies.set(SESSION_COOKIE_NAME, _session_without_purpose())
    assert deployed.get("/v1/sessions").status_code == 200


@pytest.mark.parametrize(
    "changes",
    [{"typ": "something_else"}, {"typ": ""}, {"exp": None}, {"roles": None}, {"sub": "mallory"}],
)
def test_an_old_session_must_look_like_one(deployed: TestClient, changes: dict[str, Any]) -> None:
    deployed.cookies.set(SESSION_COOKIE_NAME, _session_without_purpose(**changes))
    assert deployed.get("/v1/sessions").status_code == 401
