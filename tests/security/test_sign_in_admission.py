"""Whom Google and GitHub sign-in let in on a real database, when no e-mail domain is allowed."""

from __future__ import annotations

import json
import os
import uuid
from collections.abc import Iterator
from urllib.parse import parse_qs, urlencode, urlparse

import httpx
import pytest
from api.auth.sign_in_admission import IdpIdentity
from api.db.models import UserModel
from api.db.session import DatabaseSessionManager
from api.main import app
from api.routers import auth as auth_module
from api.routers.auth import _ensure_db_user_and_org
from fastapi.testclient import TestClient

pytestmark = pytest.mark.skipif(not os.getenv("TEST_DATABASE_URL"), reason="needs PostgreSQL")

ORIGIN = "https://majordome.test"
UNVERIFIED = "unverified@stranger.test"


def _admin(org_id: str) -> dict[str, str]:
    return {"X-Tenant-Org-Id": org_id, "X-Tenant-User-Id": f"root_{org_id}", "X-User-Role": "admin"}


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    """The providers answer with the account the test puts in the authorization code."""
    monkeypatch.setenv("NEXTAUTH_URL", ORIGIN)
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "google-id")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "google-secret")
    monkeypatch.setenv("GITHUB_CLIENT_ID", "github-id")
    monkeypatch.setenv("GITHUB_CLIENT_SECRET", "github-secret")
    monkeypatch.setenv("GITHUB_SIGN_IN_ENABLED", "true")
    monkeypatch.setenv("DEV_AUTH_BYPASS", "false")
    for name in ("SSO_ALLOWED_DOMAINS", "GOOGLE_ALLOWED_DOMAIN", "SSO_OPEN_SIGN_IN"):
        monkeypatch.delenv(name, raising=False)
    for name in ("ADMIN_EMAILS", "INITIAL_ADMIN_EMAIL"):
        monkeypatch.delenv(name, raising=False)

    def providers(request: httpx.Request) -> httpx.Response:
        if request.url.host in ("oauth2.googleapis.com", "github.com"):
            code = parse_qs(request.content.decode())["code"][0]
            return httpx.Response(200, json={"access_token": code})
        email = request.headers["authorization"].removeprefix("Bearer ")
        if request.url.host == "api.github.com":
            account = json.loads(email)
            if request.url.path == "/user/emails":
                return httpx.Response(200, json=account["emails"])
            return httpx.Response(200, json={k: account[k] for k in ("id", "login", "email")})
        profile = {"id": f"g-{email}", "email": email, "name": "Someone"}
        return httpx.Response(200, json={**profile, "verified_email": email != UNVERIFIED})

    real_client = httpx.AsyncClient
    with TestClient(app, base_url=ORIGIN, follow_redirects=False) as c:
        monkeypatch.setattr(
            auth_module.httpx,
            "AsyncClient",
            lambda **kw: real_client(transport=httpx.MockTransport(providers), **kw),
        )
        yield c


def _sign_in(
    client: TestClient, account: str, return_to: str = "/", provider: str = "google"
) -> str:
    client.cookies.clear()
    begun = client.get(f"/api/auth/{provider}/login?" + urlencode({"redirect_uri": return_to}))
    state = parse_qs(urlparse(begun.headers["location"]).query)["state"][0]
    done = client.get(f"/api/auth/{provider}/callback", params={"code": account, "state": state})
    return str(done.headers["location"]).removeprefix(ORIGIN)


def _github(email: str, *, public: str | None = None, verified: bool = True) -> str:
    """A GitHub account whose primary address is ``email``, as an authorization code."""
    number = uuid.uuid4().int % 10**9
    emails = [
        {"email": f"old-{number}@stranger.test", "primary": False, "verified": True},
        {"email": email, "primary": True, "verified": verified},
    ]
    return json.dumps({"id": number, "login": f"o{number}", "email": public, "emails": emails})


def _invite(client: TestClient, org_id: str, email: str, role: str) -> str:
    client.cookies.clear()
    body = {"email": email, "role": role}
    created = client.post("/v1/admin/invites", json=body, headers=_admin(org_id))
    assert created.status_code == 200, created.text
    return str(created.json()["token"])


def _who(client: TestClient) -> tuple[str, list[str]]:
    me = client.get("/api/auth/me").json()
    return me["org_id"], me["roles"]


def test_an_unknown_person_enters_only_once_invited(client: TestClient) -> None:
    email = f"new-{uuid.uuid4().hex[:8]}@stranger.test"
    assert _sign_in(client, email) == "/login?error=AccessDenied"

    token = _invite(client, "default_org", email, "viewer")
    someone_else = f"other-{uuid.uuid4().hex[:8]}@stranger.test"
    link = f"/invite?token={token}"
    assert _sign_in(client, someone_else, link) == "/login?error=AccessDenied"

    assert _sign_in(client, email) == "/"
    assert _who(client) == ("default_org", ["viewer"])
    assert client.post("/v1/invites/accept", json={"token": token}).status_code == 200
    assert _sign_in(client, email) == "/", "a member needs no invitation any more"


def test_an_invitation_elsewhere_opens_that_organization_only(client: TestClient) -> None:
    email = f"guest-{uuid.uuid4().hex[:8]}@stranger.test"
    token = _invite(client, "usage_org", email, "member")
    assert _sign_in(client, email) == "/login?error=AccessDenied"

    link = f"/invite?token={token}"
    assert _sign_in(client, email, link) == link
    assert _who(client) == ("usage_org", ["member"])
    assert client.post("/v1/invites/accept", json={"token": token}).status_code == 200
    organizations = client.get("/v1/me/organizations").json()["organizations"]
    assert [o["id"] for o in organizations] == ["usage_org"]

    assert _sign_in(client, email) == "/", "a member there comes back without the link"
    assert _who(client) == ("usage_org", ["member"])


@pytest.mark.parametrize("domains", ["", "stranger.test"])
def test_a_member_an_administrator_added_enters_their_own_account(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, domains: str
) -> None:
    monkeypatch.setenv("LOCAL_AUTH_ENABLED", "true")
    monkeypatch.setenv("SSO_ALLOWED_DOMAINS", domains)
    email = f"bob-{uuid.uuid4().hex[:8]}@stranger.test"
    created = client.post(
        "/v1/admin/users",
        json={"email": email, "name": "Bob", "role": "viewer"},
        headers=_admin("default_org"),
    ).json()
    password = {"email": email, "password": created["temporary_password"]}
    assert client.post("/api/auth/local/login", json=password).status_code == 200

    assert _sign_in(client, email) == "/"
    assert _who(client) == ("default_org", ["viewer"])
    assert client.get("/api/auth/me").json()["user_id"] == created["user"]["id"], (
        "no second account"
    )
    client.cookies.clear()
    known_to_the_administrator = client.post("/api/auth/local/login", json=password)
    assert known_to_the_administrator.status_code == 401
    assert _sign_in(client, email) == "/", "found by the Google account from now on"


def test_an_address_google_has_not_verified_opens_nothing(client: TestClient) -> None:
    token = _invite(client, "default_org", UNVERIFIED, "viewer")
    link = f"/invite?token={token}"
    assert _sign_in(client, UNVERIFIED, link) == "/login?error=EmailNotVerified"


def test_github_admits_by_the_verified_primary_address(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    email = f"private-{uuid.uuid4().hex[:8]}@stranger.test"
    _invite(client, "default_org", email, "viewer")
    refused = "/login?error=EmailNotVerified"
    unverified = _github(email, public=email, verified=False)
    assert _sign_in(client, unverified, provider="github") == refused
    shown_only = _github(f"other-{uuid.uuid4().hex[:8]}@stranger.test", public=email)
    assert _sign_in(client, shown_only, provider="github") == "/login?error=AccessDenied"

    assert _sign_in(client, _github(email), provider="github") == "/"
    assert _who(client) == ("default_org", ["viewer"])

    named = f"boss-{uuid.uuid4().hex[:8]}@stranger.test"
    monkeypatch.setenv("INITIAL_ADMIN_EMAIL", named)
    assert _sign_in(client, _github(named), provider="github") == "/"
    assert _who(client) == ("default_org", ["admin", "member"])


def _user_id(client: TestClient) -> str:
    return str(client.get("/api/auth/me").json()["user_id"])


def test_an_address_that_reads_like_a_members_never_opens_their_account(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    tag = uuid.uuid4().hex[:8]
    member, lookalike = f"x.{tag}@mail.test", f"x_{tag}@mail.test"
    _invite(client, "default_org", member, "admin")
    assert _sign_in(client, member) == "/"
    members_id = _user_id(client)
    assert members_id == f"usr_x_{tag}_mail_test"

    for provider, account in (("google", lookalike), ("github", _github(lookalike))):
        denied = _sign_in(client, account, provider=provider)
        assert denied == "/login?error=AccessDenied", "nobody here knows them"

    # Let in for a reason of their own, they get an account of their own, and come back to it.
    monkeypatch.setenv("SSO_ALLOWED_DOMAINS", "mail.test")
    assert _sign_in(client, lookalike) == "/"
    theirs = _user_id(client)
    assert theirs != members_id and _who(client) == ("default_org", ["member"])
    assert _sign_in(client, lookalike) == "/" and _user_id(client) == theirs

    assert _sign_in(client, member) == "/" and _user_id(client) == members_id
    assert _who(client) == ("default_org", ["admin", "member"])


async def test_who_an_id_belongs_to_when_no_provider_account_is_known_yet() -> None:
    """Accounts from before the provider's key was stored keep their ids; nobody else gets them."""
    db = DatabaseSessionManager(os.environ["TEST_DATABASE_URL"])
    org, tag = "default_org", uuid.uuid4().hex[:8]
    by_address, by_subject = f"usr_a_{tag}_mail_test", f"okta-{tag}"

    async def enter(user_id: str, email: str, idp: IdpIdentity) -> str:
        return (await _ensure_db_user_and_org(db, user_id, org, email, "P", idp=idp))[0]

    try:
        async with db.session(tenant_org_id=org) as session:
            for user_id, email in ((by_address, f"A.{tag}@mail.test"), (by_subject, "old@x.test")):
                session.add(UserModel(id=user_id, org_id=org, email=email, name="P"))
        google = "https://accounts.google.com"
        other = await enter(by_address, f"a_{tag}@mail.test", IdpIdentity(google, f"1{tag}"))
        assert other != by_address
        own = await enter(by_address, f"a.{tag}@mail.test", IdpIdentity(google, f"2{tag}"))
        assert own == by_address

        company = IdpIdentity("https://sso.old.test", by_subject, by_subject)
        assert await enter(by_subject, "renamed@x.test", company) == by_subject
        moved = IdpIdentity("https://sso.new.test", by_subject, by_subject)
        assert await enter(by_subject, "renamed@x.test", moved) == by_subject
        chosen = IdpIdentity("https://sso.new.test", by_address, "")
        assert await enter(by_address, "intruder@x.test", chosen) != by_address
    finally:
        await db.close()


def test_a_sign_in_the_database_could_not_settle_opens_no_session(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SSO_ALLOWED_DOMAINS", "mail.test")

    async def failing(*_: object, **__: object) -> None:
        raise ConnectionError("the database is restarting")

    monkeypatch.setattr(auth_module, "_provision_member", failing)
    assert _sign_in(client, f"x-{uuid.uuid4().hex[:8]}@mail.test").startswith("/login?error=")
    assert client.get("/api/auth/me").status_code == 401
