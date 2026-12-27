"""External harnesses: a subscription stays its member's own, runner tokens are shown once and
scoped to their member, and no harness secret leaves the platform unredacted."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from pathlib import Path

import pytest
from api.main import app
from api.models import AgentPersonaModel, CredentialBindingModel
from api.services.harness.runners import authenticate
from api.services.model_credentials import CredentialResolver, ModelCredentialStore
from api.services.personas import PersonaError, save_persona
from api.services.redaction import RedactionPolicy, Redactor
from api.services.settings import reset_memory_settings, save_org_config
from fastapi.testclient import TestClient
from majordome_runner.agent import Runner
from majordome_runner.hosts import NativeHost
from starlette.websockets import WebSocketDisconnect

from specifications.interfaces.llm import ModelScope

ORG = "harness_sec"
ALICE = {"X-Tenant-Org-Id": ORG, "X-Tenant-User-Id": "alice", "X-User-Role": "developer"}
BOB = {"X-Tenant-Org-Id": ORG, "X-Tenant-User-Id": "bob", "X-User-Role": "developer"}
TOKEN = "sk-ant-oat01-ALICE-PERSONAL-TOKEN-0123456789"


@pytest.fixture
def client() -> Iterator[TestClient]:
    reset_memory_settings()
    with TestClient(app) as c:
        app.state.db_manager = None
        app.state.model_credentials = ModelCredentialStore(None)
        asyncio.run(save_org_config(None, ORG, "harness", {"allow_subscriptions": True}, []))
        yield c


def _connect(
    client: TestClient, headers: dict[str, str] = ALICE, accept: bool = True
) -> dict[str, object]:
    response = client.post(
        "/v1/harness/subscriptions", json={"token": TOKEN, "accept_terms": accept}, headers=headers
    )
    return {"status": response.status_code, **(response.json() if response.content else {})}


def test_a_subscription_needs_the_notice_accepted_and_never_comes_back(client: TestClient) -> None:
    assert _connect(client, accept=False)["status"] == 422
    connected = _connect(client)
    assert connected["status"] == 200 and connected["terms_accepted"] is True
    listed = client.get("/v1/harness/subscriptions", headers=ALICE).text
    assert TOKEN not in listed and TOKEN not in str(connected)


def test_an_organization_that_does_not_allow_subscriptions_refuses_them(client: TestClient) -> None:
    asyncio.run(save_org_config(None, ORG, "harness", {"allow_subscriptions": False}, []))
    assert _connect(client)["status"] == 403


def test_a_subscription_is_invisible_to_other_members_and_to_the_key_routes(
    client: TestClient,
) -> None:
    connected = _connect(client)
    assert client.get("/v1/harness/subscriptions", headers=BOB).json() == []
    assert (
        client.delete(f"/v1/harness/subscriptions/{connected['id']}", headers=BOB).status_code
        == 404
    )
    assert all(
        c["kind"] != "subscription"
        for c in client.get("/v1/user/credentials", headers=ALICE).json()
    )
    shared = client.patch(
        f"/v1/user/credentials/{connected['id']}",
        json={"shared_with_org_agents": ["persona-x"]},
        headers=ALICE,
    )
    assert shared.status_code in (404, 422)


def test_a_subscription_never_pays_for_ordinary_model_calls(client: TestClient) -> None:
    _connect(client)
    resolver = CredentialResolver(None, app.state.model_credentials)
    scope = ModelScope(org_id=ORG, user_id="alice", requester_user_id="alice")
    assert asyncio.run(resolver.resolve(scope, "anthropic/claude-sonnet-5-5")) is None


def test_a_subscription_cannot_be_bound_to_an_agent(client: TestClient) -> None:
    connected = _connect(client)
    persona = AgentPersonaModel(
        id="persona-bound",
        name="Bound",
        role_title="x",
        system_prompt="x",
        scope="user",
        user_id="alice",
        credential_bindings=[
            CredentialBindingModel(provider="anthropic", credential_id=str(connected["id"]))
        ],
    )
    with pytest.raises(PersonaError, match="personal"):
        asyncio.run(
            save_persona(
                None, ORG, "alice", False, persona, credentials=app.state.model_credentials
            )
        )


def test_a_runner_token_is_shown_once_and_revoking_it_ends_it(client: TestClient) -> None:
    created = client.post("/v1/harness/runners", json={"name": "laptop"}, headers=ALICE).json()
    token = created["token"]
    assert token.startswith("rcrun_") and "--token" in created["connect_command"]
    assert token not in client.get("/v1/harness/runners", headers=ALICE).text
    assert client.get("/v1/harness/runners", headers=BOB).json() == []
    runner_id = created["runner"]["id"]
    assert client.delete(f"/v1/harness/runners/{runner_id}", headers=BOB).status_code == 404
    assert asyncio.run(authenticate(None, token)) is not None
    assert asyncio.run(authenticate(None, token[:-3] + "xyz")) is None
    assert client.delete(f"/v1/harness/runners/{runner_id}", headers=ALICE).status_code == 204
    assert asyncio.run(authenticate(None, token)) is None


def test_only_a_runner_from_before_the_write_fix_is_asked_to_update(client: TestClient) -> None:
    """Upgrading the platform updates no installed runner: its owner has to be told."""

    def update_asked(token: str, capabilities: dict[str, object]) -> str | None:
        hello = {"op": "hello", "token": token, "version": "0.18.0", "capabilities": capabilities}
        with client.websocket_connect("/v1/runners/connect") as socket:
            socket.send_json(hello)
            assert socket.receive_json()["op"] == "welcome"
            (runner,) = client.get("/v1/harness/runners", headers=ALICE).json()
        command = runner["update_command"]
        return None if command is None else str(command)

    created = client.post("/v1/harness/runners", json={"name": "laptop"}, headers=ALICE).json()
    assert created["runner"]["update_command"] is None
    now = Runner("http://majordome.test", created["token"], NativeHost(Path("/nowhere")))

    asked = update_asked(created["token"], {"claude": True, "codex": False})
    assert asked is not None and asked.startswith("uv tool install --force ")
    assert update_asked(created["token"], now.capabilities()) is None
    runner_id = created["runner"]["id"]
    assert client.delete(f"/v1/harness/runners/{runner_id}", headers=ALICE).status_code == 204


def test_the_runner_socket_refuses_a_bad_token(client: TestClient) -> None:
    with client.websocket_connect("/v1/runners/connect") as socket:
        socket.send_json({"op": "hello", "token": "rcrun_bad.bad.bad"})
        refused = socket.receive_json()
        assert refused["op"] == "refused" and "removed" in refused["message"]
        with pytest.raises(WebSocketDisconnect) as closed:
            socket.receive_json()
    assert closed.value.code == 4401


@pytest.mark.parametrize(
    "secret",
    [
        "sk-ant-oat01-abcdefghijklmnopqrstuvwxyz012345",
        "sk-ant-api03-abcdefghijklmnopqrstuvwxyz012345",
        "sk-proj-abcdefghijklmnopqrstuvwxyz012345",
        "rcrun_dGVzdA.run_0123456789abcdef.abcdefghijklmnopqrstuvwxyz",
    ],
)
def test_harness_secrets_are_redacted_from_output(secret: str) -> None:
    redacted, count = Redactor(RedactionPolicy.from_settings({})).redact_text(
        f"token={secret} done"
    )
    assert secret not in redacted and count >= 1


def test_plan_usage_lists_the_members_own_reports_with_when_they_were_seen(
    client: TestClient,
) -> None:
    from api.services.harness.credentials import HarnessCredentials
    from api.services.harness.runners import record_runner_quota

    connected = _connect(client)
    runner = client.post("/v1/harness/runners", json={"name": "Laptop"}, headers=ALICE).json()
    assert client.get("/v1/harness/quota", headers=ALICE).json() == []

    asyncio.run(
        HarnessCredentials(None, app.state.model_credentials).record_quota(
            ORG,
            str(connected["id"]),
            {"windows": {"five_hour": {"utilization": 24.0}}, "as_of": 1000},
        )
    )
    asyncio.run(
        record_runner_quota(
            None,
            ORG,
            runner["runner"]["id"],
            "codex",
            {"windows": {"primary": {"utilization": 10.0}}, "as_of": 2000},
        )
    )

    usage = client.get("/v1/harness/quota", headers=ALICE).json()
    assert [(u["kind"], u["source"], u["quota"]["as_of"]) for u in usage] == [
        ("codex", "runner", 2000),
        ("claude_code", "subscription", 1000),
    ]
    assert (
        usage[0]["name"] == "Laptop"
        and usage[0]["quota"]["windows"]["primary"]["utilization"] == 10
    )
    listed = client.get("/v1/harness/runners", headers=ALICE).json()
    assert listed[0]["quota"]["codex"]["as_of"] == 2000
    assert client.get("/v1/harness/quota", headers=BOB).json() == []
