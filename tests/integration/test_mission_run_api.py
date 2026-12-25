"""A mission's runs through the API, with real turns: the result handed back to the caller, a run
cancelled while its agent works, the same event run again, and who may do which."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from api.auth.session_manager import create_session_token
from api.services import teams, trigger_intake
from api.services.mission_delayed import DelayedRunStore
from api.services.mission_records import RunStore

from tests.support.missions import MissionDeployment

RESULT = {
    "kind": "caller",
    "output_schema": {
        "type": "object",
        "properties": {"risk": {"type": "integer"}},
        "required": ["risk"],
    },
}


@pytest.fixture
def deployment() -> Any:
    def forget() -> None:
        RunStore._MEMORY.clear()
        DelayedRunStore._MEMORY.clear()
        trigger_intake.reset_memory()
        teams.reset_memory_teams()

    forget()
    yield MissionDeployment()
    forget()


async def _create(deployment: MissionDeployment, **fields: Any) -> dict[str, Any]:
    body = {"name": "Assess", "scope": "org", "triggers": [{"source": "webhook"}], **fields}
    async with deployment.client() as admin:
        response = await admin.post("/v1/missions", json=body)
    assert response.status_code == 200, response.text
    return dict(response.json())


async def test_a_caller_gets_its_result_and_a_retry_names_the_same_run(
    deployment: MissionDeployment,
) -> None:
    """The member who calls cannot see the mission: it belongs to a team they are not in."""
    async with deployment.client() as admin:
        mission = await _create(
            deployment,
            triggers=[{"source": "webhook", "access": {"mode": "member", "users": ["cal"]}}],
            deliveries=[RESULT],
            scope="user",
        )
        path = f"/v1/missions/{mission['id']}/runs"
        deployment.model.steps = [
            ("call", "deliver", {"output": {"caller": {"risk": "high"}}}),
            ("call", "deliver", {"output": {"caller": {"risk": 3}}}),
        ]
        token = {"Authorization": f"Bearer {create_session_token('cal', deployment.org)}"}
        async with deployment.client("cal", "member") as caller:
            headers = {**token, "Idempotency-Key": "deploy-7"}
            first = (await caller.post(mission["inbound_path"], json={}, headers=headers)).json()
            retry = (await caller.post(mission["inbound_path"], json={}, headers=headers)).json()
            assert (first["status"], retry["status"]) == ("created", "duplicate")
            assert first["run_id"] and retry["run_id"] == first["run_id"]
            await deployment.quiet()

            run = (await caller.get(f"{path}/{first['run_id']}")).json()
            assert run["status"] == "delivered" and run["result"] == {"risk": 3}
            assert run["caller_user_id"] == "cal"
            assert (await caller.get(path)).status_code == 404, "only their own run"
        async with deployment.client("eve", "member") as other:
            assert (await other.get(f"{path}/{first['run_id']}")).status_code == 404
        assert len((await admin.get(path)).json()) == 1


async def test_a_cancelled_run_stops_its_agent_and_delivers_nothing(
    deployment: MissionDeployment,
) -> None:
    mission = await _create(deployment, triggers=[{"source": "api"}], deliveries=[RESULT])
    path = f"/v1/missions/{mission['id']}"
    deployment.model.steps = [
        ("call", "wait_for", {"target": "time", "identifier": "2"}),
        ("call", "deliver", {"output": {"caller": {"risk": 3}}}),
    ]
    async with deployment.client() as admin, deployment.client("eve", "member") as member:
        run_id = (await admin.post(f"{path}/run", json={})).json()["run_id"]
        await asyncio.sleep(0.4)
        assert (await admin.get(f"{path}/runs/{run_id}")).json()["status"] == "running"
        assert (await admin.post(f"{path}/runs/{run_id}/rerun")).status_code == 409
        # An organization's mission is everyone's to see, not to stop.
        assert (await member.get(f"{path}/runs/{run_id}")).status_code == 200
        assert (await member.post(f"{path}/runs/{run_id}/cancel")).status_code == 403

        cancelled = (await admin.post(f"{path}/runs/{run_id}/cancel")).json()
        assert cancelled["status"] == "cancelled"
        asked = len(deployment.model.requests)
        await asyncio.sleep(2.2)  # past the wait that would have woken the agent
        await deployment.quiet()
        assert len(deployment.model.requests) == asked, "the agent went on after the cancel"
        run = (await admin.get(f"{path}/runs/{run_id}")).json()
        assert run["status"] == "cancelled" and run["result"] is None
        assert (await admin.post(f"{path}/runs/{run_id}/cancel")).status_code == 409


async def test_a_waiting_run_keeps_its_id_and_can_be_cancelled(
    deployment: MissionDeployment,
) -> None:
    mission = await _create(
        deployment,
        triggers=[{"source": "webhook", "delay_minutes": 5, "access": {"mode": "url_secret"}}],
    )
    path = f"/v1/missions/{mission['id']}/runs"
    async with deployment.client() as admin:
        called = await admin.post(
            f"{mission['inbound_path']}/{mission['inbound_url_secret']}", json={}
        )
        run_id = called.json()["run_id"]
        assert (await admin.get(f"{path}/{run_id}")).json()["status"] == "scheduled"
        assert (await admin.post(f"{path}/{run_id}/cancel")).json()["status"] == "cancelled"
        assert await DelayedRunStore(None).of_mission(deployment.org, mission["id"]) == []


async def test_a_run_again_is_about_the_same_event_with_the_mission_of_now(
    deployment: MissionDeployment,
) -> None:
    mission = await _create(deployment, triggers=[{"source": "api"}])
    path = f"/v1/missions/{mission['id']}"
    async with deployment.client() as admin:
        first = (await admin.post(f"{path}/run", json={"text": "Only the billing API."})).json()
        await deployment.quiet()
        changed = await admin.patch(path, json={"instructions": "Be brief."})
        assert changed.status_code == 200 and changed.json()["name"] == "Assess"
        deployment.model.requests.clear()
        again = (await admin.post(f"{path}/runs/{first['run_id']}/rerun")).json()
        await deployment.quiet()
    assert again["run_id"] != first["run_id"] and again["session_id"] != first["session_id"]
    asked = "\n".join(str(m.content) for r in deployment.model.requests for m in r.messages)
    assert "Only the billing API." in asked and "Be brief." in asked


async def test_validating_names_every_wrong_field_and_saves_nothing(
    deployment: MissionDeployment,
) -> None:
    async with deployment.client() as admin:
        checked = await admin.post(
            "/v1/missions/validate",
            json={
                "name": "x",
                "agent_id": "no-such-agent",
                "triggers": [
                    {"source": "webhook"},
                    {"source": "schedule", "schedule": "* * * * *"},
                ],
                "deliveries": [{"kind": "pull_request"}],
                "git_repos": ["file:///etc"],
            },
        )
        assert checked.status_code == 200, checked.text
        fields = {p["field"] for p in checked.json()["problems"]}
        assert fields == {"triggers.1", "github_write", "git_repos", "agent_id"}
        assert (await admin.get("/v1/missions")).json() == []
        fine = await admin.post("/v1/missions/validate", json={"name": "x"})
        assert fine.json() == {"valid": True, "problems": []}


async def test_a_partial_change_keeps_the_rest_and_a_broken_mission_still_switches_off(
    deployment: MissionDeployment,
) -> None:
    mission = await _create(deployment, deliveries=[RESULT], git_repos=["acme/api"])
    path = f"/v1/missions/{mission['id']}"
    async with deployment.client() as admin:
        after = (await admin.patch(path, json={"name": "Renamed"})).json()
        kept = {k: v for k, v in mission.items() if not k.endswith("_secret")}
        assert {**kept, "name": "Renamed", "updated_at": 0} == {
            **{k: v for k, v in after.items() if not k.endswith("_secret")},
            "updated_at": 0,
        }
        assert (await admin.patch(path, json={"triggers": []})).status_code == 422
        # The agent its runs used is gone: nothing else about it needs to be valid to stop it.
        held = deployment.state.mission_store._memory[mission["id"]][0]
        held.agent_id = "deleted-agent"
        off = await admin.patch(path, json={"enabled": False})
        assert off.status_code == 200 and off.json()["enabled"] is False


async def test_a_missions_network_choice_reaches_the_sandbox_of_its_run(
    deployment: MissionDeployment,
) -> None:
    async with deployment.client() as admin:
        refused = await admin.post(
            "/v1/missions", json={"name": "Wide", "scope": "org", "network_access": "open"}
        )
        assert refused.status_code == 422, "a mission only narrows the organization's choice"
        mission = await _create(deployment, network_access="trusted", deliveries=[])
        assert mission["network_access"] == "trusted"
        deployment.model.steps = [("call", "bash_exec", {"command": "echo hi"})]
        started = await admin.post(f"/v1/missions/{mission['id']}/run", json={})
        assert started.status_code == 200, started.text
        await deployment.quiet()

    driver = deployment.app.state.sandbox_driver
    spec = driver._specs[started.json()["session_id"]]
    assert "registry.npmjs.org" in spec.egress_allowlist
