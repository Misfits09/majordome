"""Missions on Claude Code or Codex agents run only in a sandbox, and only where the agent's
credential may pay for them: refused when the mission is saved, enforced when a run starts."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from typing import Any

import pytest
from api.main import app
from api.models import AgentPersonaModel, HarnessSpecModel
from api.services.harness.admission import check
from api.services.harness.runners import create_runner, record_presence
from api.services.mission_records import MISSION_ID_KEY
from api.services.missions import MissionStore
from api.services.personas import save_persona
from api.services.settings import save_org_config
from fastapi.testclient import TestClient

from specifications.interfaces.harness import HarnessSpec, HarnessUnavailableError
from specifications.interfaces.session import SessionRecord

ORG = "org_mission_harness"
OWNER = {"X-Tenant-Org-Id": ORG, "X-Tenant-User-Id": "u1", "X-User-Role": "admin"}


def _agent(name: str, **harness: str) -> str:
    persona = AgentPersonaModel(
        id=f"persona-{name}", name=name, role_title="Engineer", system_prompt="You help.",
        scope="org", harness=HarnessSpecModel(kind=harness.pop("kind", "claude_code"), **harness),
    )  # fmt: skip
    return asyncio.run(save_persona(None, ORG, "u1", True, persona)).id


@pytest.fixture
def client() -> Iterator[TestClient]:
    with TestClient(app) as c:
        app.state.db_manager = None
        app.state.mission_store = MissionStore(None)
        asyncio.run(save_org_config(None, ORG, "harness", {"org_keys": True}, []))
        yield c


def _save(client: TestClient, agent_id: str, scope: str = "user") -> Any:
    body = {
        "name": "Nightly", "instructions": "Triage", "agent_id": agent_id, "scope": scope,
        "triggers": [{"source": "schedule", "schedule": "0 8 * * 1"}],
    }  # fmt: skip
    return client.post("/v1/missions", json=body, headers=OWNER)


@pytest.mark.parametrize(
    "harness, scope, refusal",
    [
        ({"auth": "subscription", "host": "runner"}, "user", "only in a sandbox"),
        ({"kind": "codex", "auth": "subscription", "host": "runner"}, "user", "only in a sandbox"),
        ({"kind": "codex", "auth": "subscription_then_api_key", "host": "runner_then_sandbox"},
         "user", "Codex subscription"),
        ({"auth": "subscription"}, "org", "owner's own requests"),
        ({"auth": "subscription"}, "user", None),
        ({"auth": "subscription_then_api_key", "host": "runner_then_sandbox"}, "user", None),
        ({"auth": "api_key"}, "org", None),
    ],
)  # fmt: skip
def test_a_mission_takes_only_an_agent_that_can_run_it_in_a_sandbox(
    client: TestClient, harness: dict[str, str], scope: str, refusal: str | None
) -> None:
    saved = _save(client, _agent(f"{scope}-{'-'.join(harness.values())}", **harness), scope)
    if refusal is None:
        assert saved.status_code == 200, saved.text
    else:
        assert saved.status_code == 422 and refusal in saved.json()["detail"]


def _mission_session(org: str) -> SessionRecord:
    return SessionRecord(
        session_id=f"s-{org}", tenant_org_id=org, tenant_user_id="u1", title="Nightly",
        metadata={MISSION_ID_KEY: "mission_1"},
    )  # fmt: skip


async def test_a_mission_run_uses_the_sandbox_even_when_the_runner_is_online() -> None:
    org = "org_mission_runner"
    await save_org_config(None, org, "harness", {"org_keys": True}, [])
    runner, _ = await create_runner(None, org, "u1", "laptop")
    await record_presence(None, org, runner.id, replica="test")
    either = HarnessSpec(kind="claude_code", auth="api_key", host="runner_then_sandbox")

    assert (await check(None, _mission_session(org), "u1", either)).host == "sandbox"
    with pytest.raises(HarnessUnavailableError, match="only in a sandbox"):
        await check(None, _mission_session(org), "u1", HarnessSpec(
            kind="claude_code", auth="api_key", host="runner"))  # fmt: skip
