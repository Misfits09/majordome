"""API bearer tokens are verified with keys found through OIDC discovery."""

from __future__ import annotations

import asyncio
import json
import os
import time
import uuid
from collections.abc import Iterator
from typing import Any

import httpx
import jwt
import pytest
from api.auth import jwt_validator, oidc_bearer
from api.auth.jwt_validator import JWTValidationError, JWTValidator
from api.auth.roles import clear_role_cache
from api.db.models import OrganizationModel, UserModel
from api.db.session import DatabaseSessionManager
from api.main import app
from api.services.memberships import ensure_membership
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient

ISSUER = "https://login.corp.test/realms/acme"


@pytest.fixture
def key_pair(monkeypatch: pytest.MonkeyPatch) -> Any:
    private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(private.public_key()))
    jwk.update({"kid": "k1", "use": "sig", "alg": "RS256"})
    discovery_calls: list[str] = []

    def fake_get(url: str, **_: object) -> httpx.Response:
        discovery_calls.append(url)
        return httpx.Response(
            200,
            json={"issuer": ISSUER, "jwks_uri": f"{ISSUER}/keys"},
            request=httpx.Request("GET", url),
        )

    monkeypatch.setattr(jwt_validator.httpx, "get", fake_get)
    monkeypatch.setattr(jwt_validator.PyJWKClient, "fetch_data", lambda self: {"keys": [jwk]})
    jwt_validator._discovered_jwks_uris.clear()
    monkeypatch.delenv("OIDC_JWKS_URL", raising=False)
    monkeypatch.delenv("OIDC_PUBLIC_KEY", raising=False)
    oidc_bearer._validator.cache_clear()
    return private, discovery_calls


def _token(private: Any, **overrides: Any) -> str:
    claims = {
        "iss": ISSUER,
        "sub": "u1",
        "org_id": "org_a",
        "exp": int(time.time()) + 300,
        **overrides,
    }
    return jwt.encode(claims, private, algorithm="RS256", headers={"kid": "k1"})


def test_keys_come_from_discovery_when_only_the_issuer_is_configured(key_pair: Any) -> None:
    private, calls = key_pair
    validator = JWTValidator(issuer=ISSUER)

    ctx = validator.validate_token(_token(private))

    assert ctx.user_id == "u1" and ctx.org_id == "org_a"
    assert calls == [f"{ISSUER}/.well-known/openid-configuration"]


def test_tokens_from_another_issuer_or_key_are_rejected(key_pair: Any) -> None:
    private, _ = key_pair
    validator = JWTValidator(issuer=ISSUER)

    with pytest.raises(JWTValidationError):
        validator.validate_token(_token(private, iss="https://evil.test"))
    other = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    with pytest.raises(JWTValidationError):
        validator.validate_token(_token(other))


def test_hmac_tokens_are_refused_whatever_the_secret(key_pair: Any) -> None:
    validator = JWTValidator(issuer=ISSUER)
    forged = jwt.encode(
        {"iss": ISSUER, "sub": "x", "org_id": "o", "exp": int(time.time()) + 60},
        "k" * 40,
        algorithm="HS256",
        headers={"kid": "k1"},
    )

    with pytest.raises(JWTValidationError):
        validator.validate_token(forged)


def test_a_discovery_document_for_a_different_issuer_is_rejected(
    key_pair: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    private, _ = key_pair
    monkeypatch.setattr(
        jwt_validator.httpx,
        "get",
        lambda url, **_: httpx.Response(
            200,
            json={"issuer": "https://impostor.test", "jwks_uri": "https://impostor.test/keys"},
            request=httpx.Request("GET", url),
        ),
    )

    with pytest.raises(JWTValidationError, match="does not match"):
        JWTValidator(issuer=ISSUER).validate_token(_token(private))


# --- Through the API ------------------------------------------------------------------------

AUDIENCE = "majordome"


@pytest.fixture
def api(key_pair: Any, monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    """The API as deployed, configured with an issuer alone: its keys come from discovery."""
    if not os.getenv("TEST_DATABASE_URL"):
        pytest.skip("memberships need PostgreSQL")
    for name in ("DEV_AUTH_BYPASS", "OIDC_AUDIENCE", "OIDC_BEARER_TRUST_CLAIMS"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("OIDC_ISSUER", ISSUER)
    clear_role_cache()
    with TestClient(app, base_url="https://majordome.test") as client:
        yield client


async def _person(subject: str, org_id: str, role: str) -> None:
    """Somebody who signed in through the provider, with ``role`` in the organization now."""
    db = DatabaseSessionManager(os.environ["TEST_DATABASE_URL"])
    async with db.session(tenant_org_id=org_id) as session:
        if await session.get(OrganizationModel, org_id) is None:
            session.add(OrganizationModel(id=org_id, name=org_id, slug=org_id))
            await session.flush()
        person = await session.get(UserModel, f"usr_{subject}")
        if person is None:
            person = UserModel(
                id=f"usr_{subject}",
                org_id=org_id,
                email=f"{subject}@corp.test",
                name="Ada",
                idp_issuer=ISSUER,
                idp_subject=subject,
            )
            session.add(person)
            await session.flush()
        (await ensure_membership(session, person.id, org_id, role)).role = role
    await db.close()
    clear_role_cache()


def _get(api: TestClient, path: str, token: str) -> int:
    return api.get(path, headers={"Authorization": f"Bearer {token}"}).status_code


def test_a_bearer_token_opens_what_its_person_holds_here_now(
    api: TestClient, key_pair: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    private, _ = key_pair
    subject, org = f"s{uuid.uuid4().hex[:8]}", f"org_{uuid.uuid4().hex[:8]}"
    asyncio.run(_person(subject, org, "admin"))
    ours = {"sub": subject, "org_id": org, "roles": ["admin"], "aud": AUDIENCE}
    admin_page = "/v1/admin/invites"

    assert _get(api, admin_page, _token(private, **ours)) == 401, "no audience is configured"

    monkeypatch.setenv("OIDC_AUDIENCE", AUDIENCE)
    assert _get(api, admin_page, _token(private, **ours)) == 200
    assert _get(api, admin_page, _token(private, **{**ours, "aud": "another-app"})) == 401
    assert _get(api, admin_page, _token(private, **{**ours, "org_id": "org_elsewhere"})) == 401
    assert _get(api, admin_page, _token(private, **{**ours, "sub": "stranger"})) == 401

    asyncio.run(_person(subject, org, "member"))
    assert _get(api, admin_page, _token(private, **ours)) == 403, "demoted, whatever it claims"
    assert _get(api, "/v1/sessions", _token(private, **ours)) == 200
    session = api.post(
        "/v1/sessions", json={}, headers={"Authorization": f"Bearer {_token(private, **ours)}"}
    ).json()
    assert session["tenant_user_id"] == f"usr_{subject}", "the account they sign in to"
    with api.websocket_connect(
        f"/v1/sessions/{session['session_id']}/ws?token={_token(private, **ours)}"
    ) as socket:
        assert socket.receive_json()["type"] == "sync"


def test_the_switch_back_trusts_what_the_token_claims(
    api: TestClient, key_pair: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    private, _ = key_pair
    monkeypatch.setenv("OIDC_JWKS_URL", f"{ISSUER}/keys")
    claimed = _token(private, sub="a-service", org_id="org_claimed", roles=["admin"])
    assert _get(api, "/v1/admin/invites", claimed) == 401

    monkeypatch.setenv("OIDC_BEARER_TRUST_CLAIMS", "true")
    assert _get(api, "/v1/admin/invites", claimed) == 200
