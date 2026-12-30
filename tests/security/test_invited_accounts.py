"""An invitation makes the account of the address it names: with a name and a password, once, and
never an account that exists."""

from __future__ import annotations

import os
import uuid
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from typing import Any

import pytest
from api.auth.local import AddressThrottle
from api.auth.session_manager import SESSION_COOKIE_NAME
from api.main import app
from api.routers import auth as auth_router
from fastapi.testclient import TestClient

pytestmark = pytest.mark.skipif(not os.getenv("TEST_DATABASE_URL"), reason="needs PostgreSQL")

CHOSEN = "an invented passphrase 61"
OTHER = "another invented passphrase 62"


def _boss(org_id: str = "default_org") -> dict[str, str]:
    return {"X-Tenant-Org-Id": org_id, "X-Tenant-User-Id": "root", "X-User-Role": "owner"}


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    monkeypatch.setenv("LOCAL_AUTH_ENABLED", "true")
    monkeypatch.setattr(auth_router, "_login_throttle", AddressThrottle(limit=1000))
    with TestClient(app, base_url="https://majordome.test") as c:
        yield c


def _address() -> str:
    return f"n{uuid.uuid4().hex[:8]}@partner.test"


def _invite(client: TestClient, email: str, role: str = "viewer", org: str = "default_org") -> str:
    body = {"email": email, "role": role}
    created = client.post("/v1/admin/invites", json=body, headers=_boss(org))
    assert created.status_code == 200, created.text
    return str(created.json()["token"])


def _look(client: TestClient, token: str) -> Any:
    return client.post("/api/auth/invitations/lookup", json={"token": token})


def _join(client: TestClient, token: str, password: str = CHOSEN, name: str = "Noa") -> Any:
    client.cookies.clear()
    body = {"token": token, "name": name, "password": password}
    return client.post("/api/auth/invitations/accept", json=body)


def _login(client: TestClient, email: str, password: str, invitation: str = "") -> Any:
    client.cookies.clear()
    body = {"email": email, "password": password, "invitation": invitation}
    return client.post("/api/auth/local/login", json=body)


def _organizations(client: TestClient) -> dict[str, str]:
    listed = client.get("/v1/me/organizations").json()["organizations"]
    return {o["id"]: o["role"] for o in listed}


def test_an_invited_person_chooses_a_password_and_signs_in_with_it(client: TestClient) -> None:
    email = _address()
    token = _invite(client, email.upper())
    seen = _look(client, token).json()
    assert (seen["email"], seen["role"], seen["has_account"], seen["can_set_password"]) == (
        email,
        "viewer",
        False,
        True,
    )
    for weak in ("short", f"{email} is mine"):
        assert _join(client, token, weak).status_code == 422
    assert _join(client, token, name="  ").status_code == 422

    joined = _join(client, token)

    assert joined.status_code == 200, joined.text
    me = client.get("/api/auth/me").json()
    assert (me["email"], me["name"], me["org_id"], me["roles"]) == (
        email, "Noa", "default_org", ["viewer"],
    )  # fmt: skip
    assert _organizations(client) == {"default_org": "viewer"}
    assert _join(client, token, OTHER).status_code == 410, "the link worked once"
    assert _look(client, token).status_code == 410
    assert _login(client, email, CHOSEN).status_code == 200


def test_the_link_opens_no_account_that_exists(client: TestClient) -> None:
    email = _address()
    assert _join(client, _invite(client, email, org="usage_org")).status_code == 200
    token = _invite(client, email, "admin")

    assert _look(client, token).json()["has_account"] is True
    refused = _join(client, token, OTHER)
    assert refused.status_code == 409 and SESSION_COOKIE_NAME not in client.cookies
    assert _login(client, email, OTHER).status_code == 401, "their password is unchanged"

    assert _login(client, email, CHOSEN, token).status_code == 200
    accepted = client.post("/v1/invites/accept", json={"token": token})
    assert accepted.status_code == 200, "signed in with that address, they accept"
    assert _organizations(client) == {"usage_org": "viewer", "default_org": "admin"}


def test_somebody_removed_comes_back_by_an_invitation(client: TestClient) -> None:
    email = _address()
    person = _join(client, _invite(client, email, "member")).json()["user_id"]
    gone = client.delete(f"/v1/admin/users/{person}", headers=_boss())
    assert gone.status_code == 200, gone.text
    refused = _login(client, email, CHOSEN)
    assert refused.status_code == 403 and "invitation" in refused.json()["detail"]

    # With the password they had.
    someone_elses = _invite(client, _address())
    assert _login(client, email, CHOSEN, someone_elses).status_code == 403
    assert _login(client, email, CHOSEN, _invite(client, email)).status_code == 200
    assert _organizations(client) == {"default_org": "viewer"}

    # Or with a new one: the old opens nothing, and the account is the same.
    assert client.delete(f"/v1/admin/users/{person}", headers=_boss()).status_code == 200
    back = _join(client, _invite(client, email), OTHER)
    assert back.status_code == 200 and back.json()["user_id"] == person
    assert client.get("/v1/sessions").status_code == 200
    assert _login(client, email, CHOSEN).status_code == 401


def test_links_of_one_address_opened_together_make_one_account(client: TestClient) -> None:
    def join(token: str) -> int:
        body = {"token": token, "name": "Noa", "password": CHOSEN}
        return client.post("/api/auth/invitations/accept", json=body).status_code

    # Two accounts for one address would leave neither able to sign in.
    for _ in range(4):
        email = _address()
        links = [_invite(client, email, org=o) for o in ("default_org", "usage_org") * 3]
        with ThreadPoolExecutor(7) as together:
            answers = sorted(together.map(join, [links[0], *links]))
        assert answers.count(200) == 1 and set(answers) <= {200, 409, 410}, answers
        assert _login(client, email, CHOSEN).status_code == 200


def test_without_password_sign_in_an_invitation_only_says_what_it_is_for(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    token = _invite(client, _address())
    monkeypatch.setenv("LOCAL_AUTH_ENABLED", "false")
    assert _look(client, token).json()["can_set_password"] is False
    assert _join(client, token).status_code == 403
    for wrong in ("rcinv_default_org.0000.invented", "nonsense", f"{token}x"):
        assert _look(client, wrong).status_code == 410
