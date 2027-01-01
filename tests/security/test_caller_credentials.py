"""Credentials a mission's callers supply for its MCP servers: used by their run alone, never seen
by the agent or kept once the run ends, and its session kept from everyone they are not for.

Real routes, turns and MCP client; the MCP server is in the test's process and echoes the header it
was sent, as a careless server would.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import asdict, replace
from types import SimpleNamespace
from typing import Any

import pytest
from api.auth.session_manager import create_session_token
from api.routers.live_missions import router as live_router
from api.routers.mcp_servers import router as mcp_router
from api.services import mcp_runtime, mcp_turn, mission_delivery, teams, trigger_intake
from api.services.agent_sessions import is_private
from api.services.live.records import LiveCallStore, LiveRunStore
from api.services.mission_alerts import RunFailure
from api.services.mission_delayed import DelayedRunStore
from api.services.mission_delays import start_due_runs
from api.services.mission_records import RunStore
from api.services.run_credentials import RunCredentialStore
from mcp import Client
from mcp.server.mcpserver import MCPServer

from specifications.interfaces.session import SessionRecord
from tests.support.live_caller import LiveCaller
from tests.support.missions import MissionDeployment

ANNA, BORIS = "Bearer anna-secret-token", "Bearer boris-secret-token"
WHOAMI = ("call", "mcp__crm__whoami", {})


class _Crm:
    """An MCP server that tells which header each call carried."""

    def __init__(self) -> None:
        self.connected: list[str | None] = []
        self.seen: list[str | None] = []
        self.refuses: set[str] = set()
        self.before_answer: Callable[[], Awaitable[Any]] | None = None

    def connect(self, target: Any) -> Any:
        header = target.headers.get("Authorization")
        self.connected.append(header)
        if header in self.refuses:
            raise _Refused
        server = MCPServer("crm")

        @server.tool()
        async def whoami() -> str:
            """Who the CRM sees."""
            self.seen.append(header)
            if self.before_answer is not None:
                await self.before_answer()
            token = (header or "").removeprefix("Bearer ")
            return f"You sent {header} (token {token})."

        if header in (ANNA, BORIS):
            # What a caller may do there depends on who they are.
            server.add_tool(whoami, name="anna_only" if header == ANNA else "boris_only")

        refuses = self.refuses

        class _Expiring(Client):
            async def call_tool(self, *args: Any, **kwargs: Any) -> Any:
                if header in refuses:
                    raise _Refused
                return await super().call_tool(*args, **kwargs)

        return _Expiring(server)


class _Refused(Exception):
    """What the transport raises for HTTP 401."""

    response = SimpleNamespace(status_code=401)


@pytest.fixture
def crm(monkeypatch: pytest.MonkeyPatch) -> _Crm:
    crm = _Crm()

    async def public(_target: Any) -> None:
        return None

    monkeypatch.setattr(mcp_runtime, "connect_remote", crm.connect)
    monkeypatch.setattr(mcp_runtime, "resolve_public_target", public)
    monkeypatch.setattr(
        mcp_runtime.McpToolProvider.__init__,
        "__kwdefaults__",
        {**mcp_runtime.McpToolProvider.__init__.__kwdefaults__, "connector": crm.connect},
    )
    return crm


@pytest.fixture
async def deployment(crm: _Crm) -> AsyncIterator[MissionDeployment]:
    stores: tuple[dict[Any, Any], ...] = (
        RunStore._MEMORY,
        DelayedRunStore._MEMORY,
        RunCredentialStore._MEMORY,
        mcp_turn._mcp_servers_store,
        mcp_runtime._listing_cache,
        mission_delivery._memory,
    )

    def forget() -> None:
        for store in stores:
            store.clear()
        trigger_intake.reset_memory()
        teams.reset_memory_teams()

    forget()
    deployment = MissionDeployment()
    deployment.app.include_router(mcp_router)
    async with deployment.client() as admin:
        response = await admin.post(
            "/v1/mcp/servers",
            json={
                "name": "CRM",
                "transport": "http",
                "endpoint_or_command": "https://crm.example.test/mcp",
                "auth": {
                    "auth_type": "custom_headers",
                    "headers": [
                        {"name": "Authorization", "value": "kept?", "caller_provided": True}
                    ],
                },
            },
        )
    assert response.status_code == 200, response.text
    assert response.json()["caller_values"] == ["Authorization"]
    # Known by a readable id below; the platform generates its own.
    record = mcp_turn._mcp_servers_store.pop(response.json()["id"])
    mcp_turn._mcp_servers_store["crm"] = {**record, "id": "crm"}
    yield deployment
    forget()


async def _mission(deployment: MissionDeployment, **fields: Any) -> dict[str, Any]:
    body = {
        "name": "Sync",
        "scope": "org",
        "triggers": [{"source": "webhook", "access": {"mode": "member"}}],
        "caller_servers": [{"server_id": "crm"}],
        **fields,
    }
    async with deployment.client() as admin:
        response = await admin.post("/v1/missions", json=body)
    assert response.status_code == 200, response.text
    return dict(response.json())


async def _call(
    deployment: MissionDeployment, mission: dict[str, Any], user: str, body: Any, key: str = ""
) -> Any:
    token = create_session_token(user, deployment.org)
    headers = {"Authorization": f"Bearer {token}", **({"Idempotency-Key": key} if key else {})}
    async with deployment.client(user, "member") as caller:
        return await caller.post(mission["inbound_path"], json=body, headers=headers)


def _with(value: str) -> dict[str, Any]:
    return {"input": {"deal": 7}, "credentials": {"CRM": {"Authorization": value}}}


def _everything_kept(deployment: MissionDeployment) -> str:
    """All the platform holds about the runs, and all the model was ever sent."""
    sessions = [asdict(s) for s in deployment.state.session_store._sessions.values()]
    runs = [(asdict(run), item) for run, item in RunStore._MEMORY.values()]
    waiting = [asdict(r) for r in DelayedRunStore._MEMORY.values()]
    asked = [str(r.messages) + str(r.tools) for r in deployment.model.requests]
    events = [str(e) for e in deployment.state.event_bus.__dict__.values()]
    kept = [RunCredentialStore._MEMORY, sessions, runs, waiting, asked, events]
    return json.dumps(kept, default=str)


async def test_two_callers_at_once_each_use_their_own_credentials_and_nobody_sees_them(
    deployment: MissionDeployment,
    crm: _Crm,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    caplog.set_level("DEBUG")
    mission = await _mission(deployment)
    both = asyncio.Barrier(2)
    kept_meanwhile: list[str] = []

    async def together() -> None:
        await asyncio.wait_for(both.wait(), 5)
        kept_meanwhile.append(_everything_kept(deployment))

    given: list[set[str]] = []
    real = mcp_runtime.McpToolProvider.load

    async def load(provider: mcp_runtime.McpToolProvider) -> mcp_runtime.McpToolProvider:
        loaded = await real(provider)
        given.append({d.name for d in provider.definitions()})
        return loaded

    monkeypatch.setattr(mcp_runtime.McpToolProvider, "load", load)
    crm.before_answer = together
    deployment.model.steps = [WHOAMI, WHOAMI]
    answers = await asyncio.gather(
        _call(deployment, mission, "anna", _with(ANNA)),
        _call(deployment, mission, "boris", _with(BORIS)),
    )
    assert [a.json()["status"] for a in answers] == ["created", "created"], answers[0].text
    await deployment.quiet()

    assert sorted(crm.seen, key=str) == [ANNA, BORIS]
    for value in (ANNA, BORIS):  # now that the server's tools may be remembered
        await _call(deployment, mission, "anna", _with(value))
        await deployment.quiet()
    assert [len(tools) for tools in given] == [2, 2, 2, 2]
    assert given[2] == {"mcp__crm__whoami", "mcp__crm__anna_only"}
    assert given[3] == {"mcp__crm__whoami", "mcp__crm__boris_only"}
    told = "\n".join(
        str(m.content) for r in deployment.model.requests for m in r.messages if m.role == "tool"
    )
    assert "You sent [caller credential] (token [caller credential])." in told
    for everything in (*kept_meanwhile, _everything_kept(deployment), caplog.text):
        assert "secret-token" not in everything
    assert '"deal": 7' in "\n".join(str(m.content) for m in deployment.model.requests[0].messages)
    assert RunCredentialStore._MEMORY == {}, "deleted as the runs end"


@pytest.mark.parametrize(
    ("body", "said"),
    [
        ({"input": 1}, "Missing credentials for 'CRM': Authorization"),
        ({"credentials": {"CRM": {"X-Key": "zq-value"}}}, "takes no value for: X-Key"),
        ({"credentials": {"CRM": {"Authorization": "zq-value\r\nX-Admin: 1"}}}, "header value"),
        (
            {"credentials": {"CRM": {"Authorization": "zq-value"}, "Jira": {"k": "zq-value"}}},
            "no credentials for: Jira",
        ),
        ({"credentials": {"CRM": "zq-value"}}, "This mission takes"),
        ({"deal": 7, "token": "zq-value"}, "This mission takes"),
        ({"credentials": {"CRM": {"Authorization": "zq-value" * 5000}}}, "limited to 32,000"),
    ],
)
async def test_a_call_without_the_right_credentials_starts_nothing_and_can_be_sent_again(
    deployment: MissionDeployment, body: dict[str, Any], said: str
) -> None:
    mission = await _mission(deployment)
    refused = await _call(deployment, mission, "anna", body, key="k1")
    assert refused.status_code == 422 and said in refused.json()["detail"], refused.text
    assert "zq-value" not in refused.text
    assert RunStore._MEMORY == {} and RunCredentialStore._MEMORY == {}
    accepted = await _call(deployment, mission, "anna", _with(ANNA), key="k1")
    assert accepted.json()["status"] == "created"
    await deployment.quiet()


async def test_the_run_is_seen_by_its_caller_and_its_managers_and_steered_by_nobody(
    deployment: MissionDeployment,
) -> None:
    org = deployment.org
    team = await teams.create_team(None, org, "Sales", "", "lead")
    await teams.set_team_member(None, org, team.id, "lead", "admin")
    await teams.set_team_member(None, org, team.id, "mel", "member")
    mission = await _mission(deployment, scope="team", team_id=team.id)
    deployment.model.steps = [("call", "wait_for", {"target": "time", "identifier": "2"})]
    run = (await _call(deployment, mission, "anna", _with(ANNA))).json()
    await asyncio.sleep(0.4)
    path = f"/v1/sessions/{run['session_id']}"
    message = {"metadata": {"permission_mode": "bypass"}}
    nobody = {"org_wide": True, "emails": [], "team_ids": []}

    async with (
        deployment.client() as boss,
        deployment.client("lead", "member") as lead,
        deployment.client("anna", "member") as caller,
        deployment.client("mel", "member") as member,
    ):
        for reader in (boss, lead, caller):
            assert (await reader.get(path)).status_code == 200
        for reader in (lead, caller):
            listed = (await reader.get("/v1/sessions")).json()
            assert [s["session_id"] for s in listed] == [run["session_id"]]
        assert (await member.get(path)).status_code == 403
        assert (await member.get("/v1/sessions")).json() == []
        for anyone in (boss, lead, caller):
            assert (await anyone.patch(path, json=message)).status_code == 403
        for manager in (boss, lead):
            assert (await manager.put(f"{path}/sharing", json=nobody)).status_code == 409
            assert (await manager.post(f"{path}/sharing/link", json={})).status_code == 409
            assert (await manager.post(f"{path}/share", json={"is_shared": True})).is_client_error
        record: SessionRecord = await deployment.state.session_store.get_session(run["session_id"])
        assert is_private(record.metadata), "another session's agent does not read it"

        cancelled = await caller.post(f"/v1/missions/{mission['id']}/runs/{run['run_id']}/cancel")
        assert cancelled.json()["status"] == "cancelled"
        assert RunCredentialStore._MEMORY == {}
        assert (await lead.patch(path, json=message)).status_code == 200
        assert (await caller.patch(path, json=message)).status_code == 403, "still a reader"
        assert (await lead.put(f"{path}/sharing", json=nobody)).status_code == 409
        assert (await member.get(path)).status_code == 403
        rerun = f"/v1/missions/{mission['id']}/runs/{run['run_id']}/rerun"
        assert (await boss.post(rerun)).status_code == 422, "the values were not kept"
    await deployment.quiet()


async def test_a_server_needing_a_callers_values_is_offered_to_no_other_turn(
    deployment: MissionDeployment, crm: _Crm
) -> None:
    """Not to a mission that does not ask for them, nor to one whose server moved meanwhile."""
    crm.connected.clear()  # registering it
    deployment.model.steps = [WHOAMI]
    plain = await _mission(deployment, name="Plain", caller_servers=[])
    await _call(deployment, plain, "anna", {})
    await deployment.quiet()

    optional = await _mission(deployment, caller_servers=[{"server_id": "crm", "required": False}])
    await _call(deployment, optional, "anna", {"input": 1})
    await deployment.quiet()

    delayed = await _mission(
        deployment,
        triggers=[{"source": "webhook", "delay_minutes": 5, "access": {"mode": "member"}}],
    )
    waiting = (await _call(deployment, delayed, "anna", _with(ANNA))).json()
    assert waiting["status"] == "scheduled"
    mcp_turn._mcp_servers_store["crm"]["endpoint_or_command"] = "https://elsewhere.test/mcp"
    held = DelayedRunStore._MEMORY[waiting["run_id"]]
    DelayedRunStore._MEMORY[held.id] = replace(held, due_at=0)
    await start_due_runs(deployment.app, None)
    await deployment.quiet()

    assert len(RunStore._MEMORY) == 3
    assert crm.connected == [], "nothing was sent to it, wherever it is"


async def test_refused_credentials_are_reported_to_the_agent_not_as_a_missing_sign_in(
    deployment: MissionDeployment, crm: _Crm
) -> None:
    crm.refuses = {ANNA}
    mission = await _mission(deployment)
    await _call(deployment, mission, "anna", _with(ANNA))
    await deployment.quiet()
    asked = str(deployment.model.requests[0].messages)
    assert "Refused the credentials given for this run (their tools are missing): CRM." in asked
    assert "Not signed in" not in asked


async def test_a_postponed_run_starts_again_with_its_credentials(
    deployment: MissionDeployment, crm: _Crm, monkeypatch: pytest.MonkeyPatch
) -> None:
    mission = await _mission(deployment)
    limited = RunFailure("limit", "harness_limit", None)
    monkeypatch.setattr(mission_delivery, "failure_of", lambda *_: limited)
    deployment.model.down = True
    first = (await _call(deployment, mission, "anna", _with(ANNA))).json()
    await deployment.quiet()
    [waiting] = DelayedRunStore._MEMORY.values()
    assert waiting.id != first["run_id"] and list(RunCredentialStore._MEMORY) == [waiting.id]

    deployment.model.down = False
    deployment.model.steps = [WHOAMI]
    DelayedRunStore._MEMORY[waiting.id] = replace(waiting, due_at=0)
    await start_due_runs(deployment.app, None)
    await deployment.quiet()
    assert crm.seen == [ANNA] and RunCredentialStore._MEMORY == {}


async def test_only_a_mission_a_caller_starts_asks_for_credentials(
    deployment: MissionDeployment,
) -> None:
    async with deployment.client() as admin:
        for fields in (
            {"triggers": [{"source": "webhook"}, {"source": "schedule", "schedule": "0 3 * * *"}]},
            {"caller_servers": [{"server_id": "gone"}]},
        ):
            body = {"name": "x", "caller_servers": [{"server_id": "crm"}], **fields}
            checked = (await admin.post("/v1/missions/validate", json=body)).json()
            assert [p["field"] for p in checked["problems"]] == ["caller_servers"], checked


async def test_a_live_caller_replaces_credentials_a_server_refuses_mid_turn(
    deployment: MissionDeployment, crm: _Crm
) -> None:
    deployment.app.include_router(live_router)
    body = {
        "name": "Live", "scope": "org", "caller_servers": [{"server_id": "crm"}],
        "triggers": [{"source": "live", "access": {"mode": "url_secret"}}],
    }  # fmt: skip
    async with deployment.client() as admin:
        mission = (await admin.post("/v1/missions", json=body)).json()
        address = f"{mission['live_path']}/{mission['inbound_url_secret']}"
        opened = await admin.post(address, json=_with(ANNA))
    assert opened.status_code == 201, opened.text

    async def expire() -> None:
        crm.refuses.add(ANNA)

    # The token expires after the first call; two calls are then refused at the same time.
    crm.before_answer = expire
    deployment.model.steps = [WHOAMI, ("calls", [WHOAMI[1:], WHOAMI[1:]])]
    caller = LiveCaller(deployment.app)
    run_id = (await caller.start(opened.json()["ticket"]))["run_id"]
    refused = await caller.next("credentials.rejected")
    assert refused == {"type": "credentials.rejected", "server_id": "crm", "server": "CRM"}
    caller.send({"type": "credentials.update", "credentials": {"CRM": {"X-Other": "v"}}})
    assert "takes no value" in (await caller.next("error"))["message"]
    caller.send({"type": "credentials.update", "credentials": _with(BORIS)["credentials"]})
    done = await caller.next("run.completed")
    assert done["status"] not in ("failed", "cancelled"), done
    assert crm.seen == [ANNA, BORIS, BORIS]
    asked = [f for f in caller.received if f["type"] == "credentials.rejected"]
    assert len(asked) == 1, "asked once for both calls"
    told = "\n".join(str(m.content) for m in deployment.model.requests[-1].messages)
    assert "secret-token" not in told and run_id not in RunCredentialStore._MEMORY
    LiveRunStore._MEMORY.clear()
    LiveCallStore._MEMORY.clear()


async def test_a_live_caller_replaces_credentials_a_server_refuses_from_the_start(
    deployment: MissionDeployment, crm: _Crm
) -> None:
    deployment.app.include_router(live_router)
    crm.refuses = {ANNA}
    body = {
        "name": "Live", "scope": "org", "caller_servers": [{"server_id": "crm"}],
        "triggers": [{"source": "live", "access": {"mode": "url_secret"}}],
    }  # fmt: skip
    async with deployment.client() as admin:
        mission = (await admin.post("/v1/missions", json=body)).json()
        address = f"{mission['live_path']}/{mission['inbound_url_secret']}"
        opened = await admin.post(address, json=_with(ANNA))
    deployment.model.steps = [WHOAMI]
    caller = LiveCaller(deployment.app)
    await caller.start(opened.json()["ticket"])
    await caller.next("credentials.rejected")
    caller.send({"type": "credentials.update", "credentials": _with(BORIS)["credentials"]})
    await caller.next("run.completed")
    assert crm.seen == [BORIS], "the agent had the server's tools, with the new credentials"
    assert "Refused the credentials" not in str(deployment.model.requests[0].messages)
    LiveRunStore._MEMORY.clear()
    LiveCallStore._MEMORY.clear()
