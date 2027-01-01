"""How long a sign-in lasts: until the person or an administrator ends it, on every replica."""

from __future__ import annotations

import asyncio
import os
import uuid
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor

import pytest
from api.auth import roles
from api.auth.local import MAX_FAILED_ATTEMPTS, AddressThrottle
from api.auth.roles import clear_role_cache
from api.auth.session_manager import SESSION_COOKIE_NAME, create_session_token
from api.db.models import FormerMemberModel, MembershipModel, UserModel
from api.db.session import DatabaseSessionManager
from api.main import app
from api.routers import auth as auth_router
from api.sockets import live_access, sidebar_socket
from fastapi.testclient import TestClient
from sqlalchemy import delete, update
from starlette.websockets import WebSocketDisconnect

ORIGIN = "https://majordome.test"
OURS = "an invented passphrase 41"
CHOSEN = "another invented passphrase 42"
ADMIN = {
    "X-Tenant-Org-Id": "default_org",
    "X-Tenant-User-Id": "root",
    "X-User-Role": "admin",
}


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    if not os.getenv("TEST_DATABASE_URL"):
        pytest.skip("people are kept in PostgreSQL")
    monkeypatch.setenv("LOCAL_AUTH_ENABLED", "true")
    monkeypatch.setattr(auth_router, "_login_throttle", AddressThrottle(limit=1000))
    with TestClient(app, base_url=ORIGIN) as c:
        yield c


def _write(statement: object, org_id: str = "default_org") -> None:
    """A change this replica is not told about, as when another one makes it."""

    async def write() -> None:
        db = DatabaseSessionManager(os.environ["TEST_DATABASE_URL"])
        async with db.session(tenant_org_id=org_id) as session:
            await session.execute(statement)  # type: ignore[call-overload]
        await db.close()

    asyncio.run(write())


def _member(client: TestClient, role: str = "member") -> dict[str, str]:
    """A new password member: their id, address and temporary password."""
    email = f"p{uuid.uuid4().hex[:8]}@acme.test"
    body = {"email": email, "name": "Pat", "role": role}
    created = client.post("/v1/admin/users", json=body, headers=ADMIN)
    assert created.status_code == 200, created.text
    held = created.json()
    return {"id": held["user"]["id"], "email": email, "password": held["temporary_password"]}


def _sign_in(client: TestClient, email: str, password: str) -> dict[str, str]:
    """Another browser: its own cookie, as a header."""
    client.cookies.clear()
    done = client.post("/api/auth/local/login", json={"email": email, "password": password})
    assert done.status_code == 200, done.text
    cookie = {"Cookie": f"{SESSION_COOKIE_NAME}={client.cookies[SESSION_COOKIE_NAME]}"}
    client.cookies.clear()
    return cookie


def _change(client: TestClient, browser: dict[str, str], current: str, new: str) -> dict[str, str]:
    body = {"current_password": current, "new_password": new}
    done = client.post("/api/auth/local/password", json=body, headers=browser)
    assert done.status_code == 200, done.text
    cookie = {"Cookie": f"{SESSION_COOKIE_NAME}={client.cookies[SESSION_COOKIE_NAME]}"}
    client.cookies.clear()
    return cookie


def _status(client: TestClient, browser: dict[str, str], path: str = "/v1/sessions") -> int:
    return client.get(path, headers=browser).status_code


def _with_own_password(
    client: TestClient, role: str = "member"
) -> tuple[dict[str, str], dict[str, str]]:
    person = _member(client, role)
    first = _sign_in(client, person["email"], person["password"])
    return person, _change(client, first, person["password"], OURS)


def _refused_socket(client: TestClient, path: str, headers: dict[str, str]) -> None:
    """The first thing a refused page hears is the close, with its reason."""
    with (
        pytest.raises(WebSocketDisconnect) as closed,
        client.websocket_connect(path, headers=headers) as socket,
    ):
        socket.receive_text()
    assert closed.value.code == 1008, path


def test_a_temporary_password_opens_nothing_but_its_change(client: TestClient) -> None:
    person = _member(client)
    browser = _sign_in(client, person["email"], person["password"])

    refused = client.get("/v1/sessions", headers=browser)
    assert (refused.status_code, refused.json()["code"]) == (403, "password_change_required")
    assert client.get("/api/auth/me", headers=browser).json()["must_change_password"] is True
    _refused_socket(client, "/v1/sidebar/ws", browser)

    changed = _change(client, browser, person["password"], OURS)
    assert _status(client, changed) == 200
    assert client.get("/api/auth/me", headers=changed).json()["must_change_password"] is False


def test_changing_the_password_ends_the_other_sign_ins(client: TestClient) -> None:
    person, laptop = _with_own_password(client)
    stolen = _sign_in(client, person["email"], OURS)
    assert _status(client, stolen) == 200

    laptop = _change(client, laptop, OURS, CHOSEN)

    assert _status(client, stolen) == 401
    gone = client.get("/api/auth/me", headers=stolen)
    assert gone.status_code == 401 and f'{SESSION_COOKIE_NAME}=""' in gone.headers["set-cookie"]
    again = client.post("/v1/auth/switch-org", json={"org_id": "default_org"}, headers=stolen)
    assert again.status_code == 401
    assert _status(client, laptop) == 200, "the browser that changed it stays signed in"


def test_an_administrators_reset_and_signing_out_everywhere_end_every_sign_in(
    client: TestClient,
) -> None:
    person, laptop = _with_own_password(client)
    phone = _sign_in(client, person["email"], OURS)

    done = client.post("/api/auth/logout-everywhere", headers=phone)
    assert done.status_code == 200 and f'{SESSION_COOKIE_NAME}=""' in done.headers["set-cookie"]
    assert (_status(client, laptop), _status(client, phone)) == (401, 401)
    assert client.post("/api/auth/logout-everywhere", headers=phone).status_code == 401

    back = _sign_in(client, person["email"], OURS)
    reset = client.post(f"/v1/admin/users/{person['id']}/reset-password", headers=ADMIN)
    assert reset.status_code == 200 and _status(client, back) == 401


def test_a_sign_in_from_before_the_upgrade_lasts_until_it_is_ended(client: TestClient) -> None:
    person, _ = _with_own_password(client)
    _write(update(UserModel).where(UserModel.id == person["id"]).values(session_version=0))
    # What earlier versions signed: no version, nor how the person signed in.
    unversioned = create_session_token(person["id"], roles=["member"])
    before = {"Cookie": f"{SESSION_COOKIE_NAME}={unversioned}"}
    clear_role_cache()
    assert _status(client, before) == 200

    assert client.post("/api/auth/logout-everywhere", headers=before).status_code == 200
    assert _status(client, before) == 401


def test_a_sign_in_made_on_another_replica_is_taken_at_once(client: TestClient) -> None:
    person, laptop = _with_own_password(client)
    assert _status(client, laptop) == 200, "this replica remembers the version for a while"
    raised = update(UserModel).where(UserModel.id == person["id"])
    _write(raised.values(session_version=UserModel.session_version + 1))

    elsewhere = create_session_token(person["id"], roles=["member"], session_version=99)
    _write(raised.values(session_version=99))

    assert _status(client, {"Cookie": f"{SESSION_COOKIE_NAME}={elsewhere}"}) == 200
    assert _status(client, laptop) == 401


def test_somebody_who_is_no_member_reads_nothing_shared_there(client: TestClient) -> None:
    person, browser = _with_own_password(client)
    shared = client.post("/v1/sessions", json={"is_shared": True}, headers=ADMIN).json()
    path = f"/v1/sessions/{shared['session_id']}"
    assert _status(client, browser, path) == 200

    _write(delete(MembershipModel).where(MembershipModel.user_id == person["id"]))
    row = {"org_id": "default_org", "user_id": person["id"], "role": "member"}
    _write(FormerMemberModel.__table__.insert().values(**row, removed_by="root", removed_at=1))
    clear_role_cache()

    for url in (path, "/v1/sessions", "/v1/agents", "/v1/usage/summary", "/v1/me/access"):
        assert _status(client, browser, url) == 401, url
    for socket in (f"{path}/ws", f"{path}/terminal", "/v1/sidebar/ws"):
        _refused_socket(client, socket, browser)


def test_guesses_of_the_current_password_lock_the_account(client: TestClient) -> None:
    person, browser = _with_own_password(client)
    guess = {"current_password": "not this passphrase", "new_password": CHOSEN}

    def attempt(_: int) -> int:
        return client.post("/api/auth/local/password", json=guess, headers=browser).status_code

    # Sent together: each must count, or a burst guesses as often as it likes.
    with ThreadPoolExecutor(8) as burst:
        answers = sorted(burst.map(attempt, range(12)))
    assert answers == [400] * MAX_FAILED_ATTEMPTS + [429] * (12 - MAX_FAILED_ATTEMPTS)

    right = {"current_password": OURS, "new_password": CHOSEN}
    locked = client.post("/api/auth/local/password", json=right, headers=browser)
    assert locked.status_code == 429 and int(locked.headers["retry-after"]) > 0
    sign_in = {"email": person["email"], "password": OURS}
    assert client.post("/api/auth/local/login", json=sign_in).status_code == 429


def test_a_sign_in_the_database_cannot_settle_is_refused(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Never with the role an address or a default would give."""
    person, _ = _with_own_password(client)
    monkeypatch.setenv("ADMIN_EMAILS", person["email"])

    async def failing(*_: object, **__: object) -> None:
        raise ConnectionError("the database is restarting")

    monkeypatch.setattr(auth_router, "_provision_member", failing)
    sign_in = {"email": person["email"], "password": OURS}
    refused = client.post("/api/auth/local/login", json=sign_in)
    assert refused.status_code == 503 and "Try again" in refused.json()["detail"]
    assert SESSION_COOKIE_NAME not in client.cookies


def test_an_open_sidebar_follows_its_members_role_and_closes_with_their_access(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    person, browser = _with_own_password(client, role="admin")
    monkeypatch.setattr(live_access, "ACCESS_CHECK_SECONDS", 0.3)
    monkeypatch.setattr(sidebar_socket, "ACCESS_CHECK_SECONDS", 0.0)
    monkeypatch.setattr(roles, "ROLE_CACHE_TTL_SECONDS", 0.0)

    def flag(session_id: str) -> None:
        url = f"/v1/sessions/{session_id}/flags"
        assert client.patch(url, json={"is_pinned": True}, headers=ADMIN).status_code == 200

    def session(shared: bool) -> str:
        made = client.post("/v1/sessions", json={"is_shared": shared}, headers=ADMIN)
        return str(made.json()["session_id"])

    private, shared = session(False), session(True)
    with client.websocket_connect("/v1/sidebar/ws", headers=browser) as ws:
        assert ws.receive_json() == {"type": "ready"}
        flag(private)
        assert ws.receive_json()["session_id"] == private, "an administrator sees every session"

        demote = update(MembershipModel).where(MembershipModel.user_id == person["id"])
        _write(demote.values(role="member"))
        flag(private)
        flag(shared)
        assert ws.receive_json()["session_id"] == shared, "a member only what is shared"

        everywhere = client.post("/api/auth/logout-everywhere", headers=browser)
        assert everywhere.status_code == 200, everywhere.text
        with pytest.raises(WebSocketDisconnect) as closed:
            ws.receive_json()
    assert closed.value.code == 1008


def test_a_preview_link_lasts_as_long_as_the_sign_in_that_made_it(client: TestClient) -> None:
    _, browser = _with_own_password(client)
    created = client.post("/v1/sessions", json={"title": "pv"}, headers=browser)
    assert created.status_code == 200, created.text
    path = f"/v1/sessions/{created.json()['session_id']}/preview"

    def link() -> str:
        return str(client.post(path, json={"port": 3000}, headers=browser).json()["url"])

    url = link()
    # Past the access check: only the sandbox is missing.
    assert client.get(url).status_code == 409

    ended = client.post("/api/auth/logout-everywhere", headers=browser)
    assert ended.status_code == 200, ended.text

    assert client.get(url).status_code == 403
