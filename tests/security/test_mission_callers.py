"""Who may call a mission's webhook: how a caller proves itself, where it calls from behind
proxies, and that one accepted call starts one run however often it is sent."""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import Iterator
from typing import Any

import httpx
import pytest
from api.auth.session_manager import create_session_token
from api.logging_config import AddressSecretFilter
from api.main import app
from api.services import mission_delays, teams, trigger_intake
from api.services.mission_runs import RunOutcome
from api.services.missions import MissionStore
from api.services.outbound_webhooks import sign
from fastapi.testclient import TestClient

ORG = "callers_org"
ADMIN = {"X-Tenant-Org-Id": ORG, "X-Tenant-User-Id": "boss", "X-User-Role": "admin"}
PROXY = "10.0.0.5"
OFFICE = "203.0.113.7"


@pytest.fixture
def started(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    events: list[Any] = []

    async def start(_app: Any, mission: Any, event: Any, **_: Any) -> RunOutcome:
        await asyncio.sleep(0)
        events.append(event)
        return RunOutcome("created", "s1", mission.id, "run_1")

    monkeypatch.setattr(mission_delays, "start_run", start)
    return events


@pytest.fixture
def client(started: list[Any]) -> Iterator[TestClient]:
    with TestClient(app, client=(PROXY, 4000)) as c:
        app.state.db_manager = None
        app.state.mission_store = MissionStore(None)
        teams.reset_memory_teams()
        trigger_intake.reset_memory()
        yield c
        teams.reset_memory_teams()
        trigger_intake.reset_memory()


def _create(client: TestClient, **access: Any) -> dict[str, Any]:
    response = client.post(
        "/v1/missions",
        json={
            "name": "Called",
            "scope": "org",
            "triggers": [{"source": "webhook", "access": access}],
        },
        headers=ADMIN,
    )
    assert response.status_code == 200, response.text
    return dict(response.json())


def _bearer(user: str, org: str = ORG, role: str = "member") -> dict[str, str]:
    return {"Authorization": f"Bearer {create_session_token(user, org, roles=[role])}"}


def _signature(secret: str, body: bytes = b"{}") -> dict[str, str]:
    now = int(time.time())
    return {"X-Majordome-Timestamp": str(now), "X-Majordome-Signature": sign(secret, now, body)}


def test_the_address_secret_opens_only_its_own_mode_and_dies_when_rotated(
    client: TestClient, started: list[Any]
) -> None:
    mission = _create(client, mode="url_secret")
    path, secret = mission["inbound_path"], mission["inbound_url_secret"]
    assert mission["inbound_secret"] is None
    assert client.post(f"{path}/{secret}", json={"a": 1}).json()["status"] == "created"
    assert client.post(path, json={}).status_code == 401
    assert client.post(f"{path}/rcu_guess", json={}).status_code == 401

    shown = client.get(f"/v1/missions/{mission['id']}", headers=ADMIN).text
    kept = app.state.mission_store._memory[mission["id"]][1]
    assert secret not in shown and secret not in json.dumps(kept)

    rotated = client.post(f"/v1/missions/{mission['id']}/secrets/inbound_url", headers=ADMIN).json()
    assert client.post(f"{path}/{secret}", json={}).status_code == 401
    assert client.post(f"{path}/{rotated['secret']}", json={}).status_code == 200

    # Back to signed calls: the address that worked a moment ago proves nothing any more.
    signed = client.put(
        f"/v1/missions/{mission['id']}",
        json={"name": "Called", "scope": "org", "triggers": [{"source": "webhook"}]},
        headers=ADMIN,
    ).json()
    assert client.post(f"{path}/{rotated['secret']}", json={}).status_code == 401
    good = _signature(signed["inbound_secret"])
    assert client.post(path, content=b"{}", headers=good).status_code == 200
    assert len(started) == 3


def test_only_the_members_and_teams_named_may_call_and_the_right_ends_with_the_team(
    client: TestClient, started: list[Any]
) -> None:
    team = client.post("/v1/teams", json={"name": "Ops"}, headers=ADMIN).json()["id"]
    asyncio.run(teams.set_team_member(None, ORG, team, "olive", "member"))
    path = _create(client, mode="member", users=["ursula"], teams=[team])["inbound_path"]

    def call(headers: dict[str, str]) -> int:
        return client.post(path, json={}, headers=headers).status_code

    assert call(_bearer("ursula")) == 200
    assert call(_bearer("olive")) == 200
    assert [e.actor for e in started] == ["ursula", "olive"]
    assert call(_bearer("stranger")) == 403
    assert call(_bearer("ursula", role="viewer")) == 403
    assert call(_bearer("ursula", org="another_org")) == 401
    assert call({}) == 401
    # A cookie is sent by the browser with any site's request: it never starts a run.
    assert call({"Cookie": f"majordome_session={create_session_token('ursula', ORG)}"}) == 401

    asyncio.run(teams.remove_team_member(None, ORG, team, "olive"))
    assert call(_bearer("olive")) == 403
    assert len(started) == 2


@pytest.mark.parametrize(
    ("trusted", "forwarded", "status"),
    [
        ("10.0.0.0/8", OFFICE, 200),
        ("10.0.0.0/8", f"{OFFICE}, 10.1.1.1", 200),
        ("10.0.0.0/8", f"{OFFICE}:5123", 200),
        # The caller wrote the office's address itself; the proxy appended the real one.
        ("10.0.0.0/8", f"{OFFICE}, 198.51.100.9", 403),
        ("10.0.0.0/8", f"{OFFICE}, garbage", 403),
        ("10.0.0.0/8", "", 403),
        # Nobody said the peer is a proxy: what it forwards is only its word.
        ("", OFFICE, 403),
        ("192.168.0.0/16", OFFICE, 403),
        ("not-a-range", OFFICE, 403),
    ],
)
def test_an_ip_range_holds_against_a_forged_forwarded_address(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, trusted: str, forwarded: str, status: int
) -> None:
    monkeypatch.setenv("MAJORDOME_TRUSTED_PROXIES", trusted)
    mission = _create(client, mode="url_secret", ip_ranges=["203.0.113.0/24"])
    address = f"{mission['inbound_path']}/{mission['inbound_url_secret']}"
    headers = {"X-Forwarded-For": forwarded} if forwarded else {}
    assert client.post(address, json={}, headers=headers).status_code == status


def test_a_captured_call_starts_nothing_even_under_another_idempotency_key(
    client: TestClient, started: list[Any]
) -> None:
    mission = _create(client)
    signed = _signature(mission["inbound_secret"])

    def send(headers: dict[str, str]) -> str:
        response = client.post(mission["inbound_path"], content=b"{}", headers=headers)
        return str(response.json()["status"])

    assert send({**signed, "Idempotency-Key": "one"}) == "created"
    assert send(signed) == "duplicate"
    assert send({**signed, "Idempotency-Key": "two"}) == "duplicate"
    assert len(started) == 1


async def test_the_same_call_sent_at_once_starts_one_run(
    client: TestClient, started: list[Any]
) -> None:
    mission = _create(client, mode="url_secret")
    address = f"{mission['inbound_path']}/{mission['inbound_url_secret']}"
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://api") as sender:
        answers = await asyncio.gather(
            *(
                sender.post(address, json={}, headers={"Idempotency-Key": "deploy-42"})
                for _ in range(8)
            )
        )
    assert sorted(a.json()["status"] for a in answers) == ["created", *["duplicate"] * 7]
    assert len(started) == 1


@pytest.mark.parametrize(
    ("triggers", "reason"),
    [
        ([{"source": "webhook", "access": {"ip_ranges": ["10.0.0.0/99"]}}], "IP address"),
        ([{"source": "webhook", "access": {"users": ["u1"]}}], "members call"),
        ([{"source": "api", "access": {"mode": "member"}}], "called"),
        ([{"source": "webhook", "access": {"mode": "member", "teams": ["gone"]}}], "team"),
        (
            [{"source": "webhook"}, {"source": "webhook", "access": {"mode": "url_secret"}}],
            "same callers",
        ),
    ],
)
def test_a_policy_that_would_not_hold_is_refused(
    client: TestClient, triggers: list[dict[str, Any]], reason: str
) -> None:
    refused = client.post(
        "/v1/missions", json={"name": "m", "scope": "org", "triggers": triggers}, headers=ADMIN
    )
    assert refused.status_code == 422 and reason in refused.json()["detail"]


@pytest.mark.parametrize("surface", ["webhooks", "live"])
def test_the_address_secret_is_masked_in_uvicorns_access_log(surface: str) -> None:
    from uvicorn.logging import AccessFormatter

    path = f"/v1/{surface}/missions/org/mission_1/rcu_topsecret"
    record = logging.LogRecord(
        "uvicorn.access", logging.INFO, "", 0, '%s - "%s %s HTTP/%s" %d',
        ("1.2.3.4:5", "POST", path, "1.1", 200), None,
    )  # fmt: skip
    assert AddressSecretFilter().filter(record)
    line = AccessFormatter('%(client_addr)s "%(request_line)s" %(status_code)s').format(record)
    assert "topsecret" not in line and "/mission_1/***" in line
