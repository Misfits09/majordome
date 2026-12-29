"""Live mission runs end to end: the caller's tools and credentials, what losing the connection
does to the work, and coming back to it. Real routes, sockets, turns and stores; the model is
scripted and the MCP server is in the test's process."""

from __future__ import annotations

import asyncio
import os
import time
import uuid
from collections.abc import AsyncIterator
from dataclasses import replace
from typing import Any

import pytest
from api.auth.session_manager import create_session_token
from api.db.models import OrganizationModel, UserModel
from api.db.session import DatabaseSessionManager
from api.db.store import ResumableTurn
from api.events_shared import PostgresEventBus, asyncpg_dsn
from api.routers.live_missions import router as live_router
from api.routers.mcp_servers import router as mcp_router
from api.services import mcp_runtime, mcp_turn, mission_owner, missions, trigger_intake
from api.services.live import lifecycle, wake
from api.services.live.records import LiveCallStore, LiveRunStore
from api.services.mission_records import RunStore
from api.services.mission_settling import run_turn_ended, settle_ended_runs
from api.services.run_credentials import RunCredentialStore
from api.turns.tasks import resume_claimed_turn

from tests.support.live_caller import LiveCaller
from tests.support.missions import MissionDeployment

TEST_DB_URL = os.getenv("TEST_DATABASE_URL", "")
ADMIN_DB_URL = os.getenv("ADMIN_DATABASE_URL", "")

ASK = {
    "name": "ask_operator",
    "description": "Ask the operator.",
    "input_schema": {"type": "object", "properties": {"question": {"type": "string"}}},
}
CALL = ("call", "mcp__caller__ask_operator", {"question": "Deploy?"})
LIVE = {"ping_seconds": 5, "allowed_misses": 1, "grace_seconds": 0, "resume_minutes": 60}


@pytest.fixture
async def deployment() -> AsyncIterator[MissionDeployment]:
    stores: tuple[dict[Any, Any], ...] = (
        RunStore._MEMORY, LiveRunStore._MEMORY, LiveCallStore._MEMORY,
        RunCredentialStore._MEMORY, mcp_turn._mcp_servers_store, mcp_runtime._listing_cache,
    )  # fmt: skip

    def forget() -> None:
        for store in stores:
            store.clear()
        trigger_intake.reset_memory()

    forget()
    deployment = MissionDeployment()
    deployment.app.include_router(live_router)
    deployment.app.include_router(mcp_router)
    yield deployment
    await deployment.quiet()
    forget()


async def _open(
    deployment: MissionDeployment, live: dict[str, Any], boss: str = "boss", **fields: Any
) -> Any:
    """(mission as the API shows it, how to open a run of it)."""
    body = {
        "name": "Live", "scope": "org", "deliveries": [{"kind": "caller"}],
        "triggers": [{"source": "live", "access": {"mode": "url_secret"}, "live": live}],
        **fields,
    }  # fmt: skip
    async with deployment.client(boss) as admin:
        created = await admin.post("/v1/missions", json=body)
    assert created.status_code in (200, 201), created.text
    return created.json()


async def _ticket(deployment: MissionDeployment, mission: Any, **body: Any) -> dict[str, Any]:
    address = f"{mission['live_path']}/{mission['inbound_url_secret']}"
    async with deployment.client() as anyone:
        response = await anyone.post(address, json={"input": {"job": 7}, "tools": [ASK], **body})
    assert response.status_code == 201, response.text
    opened: dict[str, Any] = response.json()
    return opened


async def _until(check: Any, seconds: float = 8.0) -> None:
    deadline = time.monotonic() + seconds
    while not check():
        assert time.monotonic() < deadline, "it never happened"
        await asyncio.sleep(0.02)


def _asked(deployment: MissionDeployment) -> str:
    return "\n".join(str(m.content) for m in deployment.model.requests[-1].messages)


DELIVER = ("call", "deliver", {"output": {"caller": {"summary": "Deployed."}}})


async def test_the_agent_uses_the_callers_tools_and_the_caller_gets_the_result(
    deployment: MissionDeployment,
) -> None:
    # The agent has no tool list entry for it, asks before every command, and defers its tools:
    # none of it may keep the caller's tool from the agent, nor ask anyone to approve it.
    mission = await _open(deployment, LIVE, permission_mode="ask")
    deployment.model.steps = [CALL, DELIVER]
    opened = await _ticket(deployment, mission)
    assert RunStore._MEMORY == {}, "nothing runs before the caller is connected"

    caller = LiveCaller(deployment.app)
    started = await caller.start(opened["ticket"])
    assert "session_id" not in started, "the caller is not a member"
    call = await caller.next("tool.call")
    assert (call["name"], call["arguments"]) == ("ask_operator", {"question": "Deploy?"})
    offered = {t.name for t in deployment.model.requests[0].tools}
    assert "mcp__caller__ask_operator" in offered and "ask_question" not in offered
    assert '"job": 7' in _asked(deployment)

    caller.send({"type": "tool.result", "call_id": call["call_id"], "output": {"answer": "go"}})
    caller.send({"type": "tool.result", "call_id": call["call_id"], "output": "too late"})
    assert (await caller.next("error"))["call_id"] == call["call_id"]
    done = await caller.next("run.completed")
    assert (done["status"], done["result"]) == ("delivered", {"summary": "Deployed."})
    await caller.next("closed")
    assert caller.close_code == 1000
    assert '{"answer": "go"}' in _asked(deployment)

    again = LiveCaller(deployment.app)
    again.send({"type": "start", "ticket": opened["ticket"]})
    await again.next("closed")
    assert again.close_code == 4401, "a ticket works once"


async def test_a_lost_caller_pauses_the_run_and_only_its_token_resumes_it(
    deployment: MissionDeployment,
) -> None:
    mission = await _open(deployment, LIVE)
    deployment.model.steps = [CALL]
    caller = LiveCaller(deployment.app)
    first = await caller.start((await _ticket(deployment, mission))["ticket"])
    lost = await caller.next("tool.call")
    await caller.leave()
    run_id = first["run_id"]
    await _until(lambda: LiveRunStore._MEMORY[run_id].state == "paused")

    run, _ = RunStore._MEMORY[run_id]
    assert run.status == "paused" and run.finished_at is None
    # A restart finds the turn cut off: the run still waits for its caller, not for the server.
    asked = len(deployment.model.requests)
    interrupted = ResumableTurn("trace", run.session_id, deployment.org, 0)
    await resume_claimed_turn(deployment.app, interrupted)
    await deployment.quiet()
    assert len(deployment.model.requests) == asked

    stranger = LiveCaller(deployment.app)
    stranger.send(
        {"type": "resume", "resume_token": first["resume_token"].replace("mlr_", "mlr_x")}
    )
    await stranger.next("closed")
    assert stranger.close_code == 4401

    deployment.model.steps = [*deployment.model.steps, CALL, DELIVER]
    back = LiveCaller(deployment.app)
    second = await back.resume(first["resume_token"])
    call = await back.next("tool.call")
    assert call["call_id"] != lost["call_id"] and not call["redelivered"], "never run twice for it"
    assert "no result" in _asked(deployment)

    thief = LiveCaller(deployment.app)
    thief.send({"type": "resume", "resume_token": first["resume_token"]})
    await thief.next("closed")
    assert thief.close_code == 4401, "a token that was replaced is spent"

    back.send({"type": "tool.result", "call_id": call["call_id"], "output": "yes"})
    assert (await back.next("run.completed"))["status"] == "delivered"
    late = LiveCaller(deployment.app)
    late.send({"type": "resume", "resume_token": second["resume_token"]})
    assert (await late.next("run.completed"))["result"] == {"summary": "Deployed."}


async def test_a_short_loss_stops_nothing_and_the_unanswered_call_is_sent_again(
    deployment: MissionDeployment,
) -> None:
    mission = await _open(deployment, {**LIVE, "grace_seconds": 30})
    deployment.model.steps = [CALL, DELIVER]
    caller = LiveCaller(deployment.app)
    first = await caller.start((await _ticket(deployment, mission))["ticket"])
    call = await caller.next("tool.call")
    await caller.leave()

    # The answer to this resume is lost with its connection: the token it replaced still works.
    unlucky = LiveCaller(deployment.app, answers_pings=False)
    await unlucky.resume(first["resume_token"])
    back = LiveCaller(deployment.app)
    await back.resume(first["resume_token"])
    await unlucky.next("closed")
    assert unlucky.close_code == 4409

    again = await back.next("tool.call")
    assert again["call_id"] == call["call_id"] and again["redelivered"]
    back.send({"type": "tool.result", "call_id": call["call_id"], "output": "yes"})
    assert (await back.next("run.completed"))["status"] == "delivered"
    assert len(LiveCallStore._MEMORY) == 1, "the turn went on: it asked once"


async def test_a_caller_that_answers_no_ping_is_taken_for_gone(
    deployment: MissionDeployment, monkeypatch: pytest.MonkeyPatch
) -> None:
    mission = await _open(deployment, {**LIVE, "resume_minutes": 0})
    stored = await deployment.state.mission_store.get(deployment.org, mission["id"])
    [trigger] = stored.triggers
    # Below what the API allows, so the test does not wait for real pings.
    quick = replace(trigger, live=replace(trigger.live, ping_seconds=0.1))
    monkeypatch.setattr(missions, "validate", lambda mission: mission)
    await deployment.state.mission_store.save(replace(stored, triggers=(quick,)))
    deployment.model.steps = [CALL]
    silent = LiveCaller(deployment.app, answers_pings=False)
    run_id = (await silent.start((await _ticket(deployment, mission))["ticket"]))["run_id"]
    await silent.next("closed")
    assert silent.close_code == 4408
    # Nobody may resume it: it ends, and nothing of it goes on.
    await _until(lambda: RunStore._MEMORY[run_id][0].status == "failed")
    await deployment.quiet()
    assert {c.state for c in LiveCallStore._MEMORY.values()} == {"cancelled"}


async def test_the_late_end_of_a_stopped_turn_does_not_end_the_run_its_caller_resumed(
    deployment: MissionDeployment, monkeypatch: pytest.MonkeyPatch
) -> None:
    mission = await _open(deployment, LIVE)
    deployment.model.steps = [CALL]
    caller = LiveCaller(deployment.app)
    first = await caller.start((await _ticket(deployment, mission))["ticket"])
    await caller.next("tool.call")
    await caller.leave()
    run_id = first["run_id"]
    await _until(lambda: LiveRunStore._MEMORY[run_id].state == "paused")
    go_on = lifecycle._work_on

    async def after_the_late_word(app: Any, run: Any, *args: Any, **choices: Any) -> None:
        run_turn_ended(app, run.org_id, run.run_id)
        await deployment.quiet()
        await go_on(app, run, *args, **choices)

    monkeypatch.setattr(lifecycle, "_work_on", after_the_late_word)
    deployment.model.steps = [*deployment.model.steps, DELIVER]
    back = LiveCaller(deployment.app)
    await back.resume(first["resume_token"])
    done = await back.next("run.completed")
    assert (done["status"], done["result"]) == ("delivered", {"summary": "Deployed."})


async def test_a_run_whose_replica_died_is_paused_then_forgotten_by_the_sweep(
    deployment: MissionDeployment,
) -> None:
    mission = await _open(deployment, LIVE)
    deployment.model.steps = [CALL]
    caller = LiveCaller(deployment.app)
    run_id = (await caller.start((await _ticket(deployment, mission))["ticket"]))["run_id"]
    await caller.next("tool.call")
    unused = (await _ticket(deployment, mission))["run_id"]

    async def later(run: str, seconds: int) -> None:
        held = LiveRunStore._MEMORY[run]
        LiveRunStore._MEMORY[run] = replace(
            held, seen_at=held.seen_at - seconds, changed_at=held.changed_at - seconds
        )
        await lifecycle.sweep(deployment.app, None)

    await later(run_id, 5)
    assert LiveRunStore._MEMORY[run_id].state == "connected"
    await _until(lambda: LiveRunStore._MEMORY[run_id].resume_token != "")
    await later(run_id, 30)
    assert RunStore._MEMORY[run_id][0].status == "paused"
    await later(run_id, 3700)
    ended = RunStore._MEMORY[run_id][0]
    assert ended.status == "failed" and "did not come back" in (ended.error or "")
    await later(unused, 80)
    assert unused not in LiveRunStore._MEMORY
    await caller.leave()


async def test_the_caller_steers_and_cancels_its_run(deployment: MissionDeployment) -> None:
    mission = await _open(deployment, LIVE)
    deployment.model.steps = [CALL, CALL]
    caller = LiveCaller(deployment.app)
    run_id = (await caller.start((await _ticket(deployment, mission))["ticket"]))["run_id"]
    call = await caller.next("tool.call")
    caller.send({"type": "message", "text": "Use the staging cluster."})
    caller.send({"type": "tool.result", "output": "no call id"})
    assert "call_id" in (await caller.next("error"))["message"]
    caller.send({"type": "tool.result", "call_id": call["call_id"], "output": "yes"})
    second = await caller.next("tool.call")
    assert "Use the staging cluster." in _asked(deployment)
    caller.send({"type": "cancel"})
    done = await caller.next("run.completed")
    assert done["status"] == "cancelled"
    await deployment.quiet()
    assert LiveCallStore._MEMORY[second["call_id"]].state == "cancelled"
    assert RunStore._MEMORY[run_id][0].status == "cancelled"


async def test_what_a_caller_may_declare_is_bounded(deployment: MissionDeployment) -> None:
    mission = await _open(deployment, LIVE)
    address = f"{mission['live_path']}/{mission['inbound_url_secret']}"
    refused = [
        {"tools": [{**ASK, "name": "a b"}]},
        {"tools": [ASK, ASK]},
        {"tools": [{**ASK, "name": f"t{i}"} for i in range(21)]},
        {"tools": [{**ASK, "description": "d" * 2000, "name": f"t{i}"} for i in range(10)]},
        {"tools": [{**ASK, "input_schema": {"type": "object", "properties": 3}}]},
        {"credentials": {"crm": {"Authorization": "Bearer hidden-value"}}},
    ]
    async with deployment.client() as anyone:
        for body in refused:
            response = await anyone.post(address, json=body)
            assert response.status_code == 422, body
            assert "hidden-value" not in response.text
        wrong = await anyone.post(f"{mission['live_path']}/rcu_wrong", json={"tools": [ASK]})
        assert wrong.status_code == 401
        rerun = await anyone.post(f"/v1/missions/{mission['id']}/run", json={"text": "x"})
        assert rerun.status_code == 200, "Run now still starts an ordinary run"
    assert LiveRunStore._MEMORY == {}


@pytest.mark.skipif(not (TEST_DB_URL and ADMIN_DB_URL), reason="TEST/ADMIN_DATABASE_URL not set")
async def test_a_caller_comes_back_on_another_replica() -> None:
    db, admin = DatabaseSessionManager(TEST_DB_URL), DatabaseSessionManager(ADMIN_DB_URL)
    dsn = asyncpg_dsn(TEST_DB_URL)
    buses = [PostgresEventBus(db, dsn), PostgresEventBus(db, dsn)]
    for bus in buses:
        await bus.start()
    org = f"org_live_{uuid.uuid4().hex[:8]}"
    async with admin.session() as session:
        session.add(OrganizationModel(id=org, name=org, slug=org.replace("_", "-")))
        await session.flush()
        session.add(UserModel(id=f"boss_{org}", org_id=org, email=f"{org}@x.test", name="Boss"))
    here, there = (MissionDeployment(db, bus, dsn, org) for bus in buses)
    for replica in (here, there):
        replica.app.include_router(live_router)
    try:
        await _two_replicas(here, there, RunStore(db), LiveRunStore(db), admin)
    finally:
        for replica in (here, there):
            await replica.quiet()
        for bus in buses:
            await bus.close()
        await db.close()
        await admin.close()


async def _two_replicas(
    here: MissionDeployment,
    there: MissionDeployment,
    runs: RunStore,
    live: LiveRunStore,
    admin: DatabaseSessionManager,
) -> None:
    mission = await _open(here, {**LIVE, "grace_seconds": 3}, boss=f"boss_{here.org}")
    here.model.steps = [CALL, CALL]
    caller = LiveCaller(here.app)
    first = await caller.start((await _ticket(here, mission))["ticket"])
    run_id = first["run_id"]
    call = await caller.next("tool.call")
    await caller.leave()

    # The turn goes on where it was: its answer comes from the other replica.
    back = LiveCaller(there.app)
    second = await back.resume(first["resume_token"])
    assert (await back.next("tool.call"))["call_id"] == call["call_id"]
    back.send({"type": "tool.result", "call_id": call["call_id"], "output": "from there"})
    await back.next("tool.call")
    assert "from there" in _asked(here) and there.model.requests == []

    # Lost for good: the replica that held the connection stops the turn the other one runs.
    await back.leave()
    held = await live.get(here.org, run_id)
    deadline = time.monotonic() + 12
    while held is None or held.state != "paused":
        assert time.monotonic() < deadline, held
        await asyncio.sleep(0.1)
        held = await live.get(here.org, run_id)
    assert not here.state.orchestrator.is_running(held.session_id)
    found = await runs.get(here.org, run_id)
    assert found is not None and found[0].status == "paused"
    await RunCredentialStore(None).sweep(admin)
    await settle_ended_runs(here.app, admin)
    assert (await runs.get(here.org, run_id) or found)[0].status == "paused"

    there.model.steps = [DELIVER]
    again = LiveCaller(there.app)
    await again.resume(second["resume_token"])
    done = await again.next("run.completed")
    assert (done["status"], done["result"]) == ("delivered", {"summary": "Deployed."})
    # Named by what each step was asked last: a third says what woke the stopped turn.
    asked_last = [str(r.messages[-1].content)[-200:] for r in here.model.requests]
    assert len(asked_last) == 2, f"the stopped turn asked its model nothing more: {asked_last}"


async def test_a_call_opened_again_by_its_caller_gets_a_new_ticket_for_the_same_run(
    deployment: MissionDeployment, monkeypatch: pytest.MonkeyPatch
) -> None:
    access = {"mode": "member", "users": ["olive", "pat"]}
    mission = await _open(
        deployment, LIVE, triggers=[{"source": "live", "access": access, "live": LIVE}]
    )

    async def call(user: str) -> Any:
        token = f"Bearer {create_session_token(user, deployment.org)}"
        headers = {"Authorization": token, "Idempotency-Key": "deploy-7"}
        async with deployment.client(user, "member") as member:
            return await member.post(mission["live_path"], json={"tools": [ASK]}, headers=headers)

    # Refused before anything was kept: the call was not taken.
    with monkeypatch.context() as full:
        full.setattr(lifecycle, "MAX_LIVE_RUNS_PER_MISSION", 0)
        assert (await call("olive")).status_code == 429

    lost, again = (await call("olive")).json(), (await call("olive")).json()
    assert again["run_id"] == lost["run_id"] and again["ticket"] != lost["ticket"]
    other = (await call("pat")).json()
    assert other["run_id"] != lost["run_id"], (
        "a key is its caller's, never a way into another's run"
    )

    refused = LiveCaller(deployment.app)
    refused.send({"type": "start", "ticket": lost["ticket"]})
    await refused.next("closed")
    assert refused.close_code == 4401
    deployment.model.steps = [DELIVER]
    caller = LiveCaller(deployment.app)
    assert (await caller.start(again["ticket"]))["run_id"] == lost["run_id"]
    await caller.next("run.completed")
    assert (await call("olive")).status_code == 409, "it ran"


async def test_a_member_who_calls_may_read_the_session_and_others_are_refused(
    deployment: MissionDeployment,
) -> None:
    access = {"mode": "member", "users": ["olive"]}
    trigger = {"source": "live", "access": access, "live": {**LIVE, "events": "messages"}}
    mission = await _open(deployment, LIVE, triggers=[trigger])

    async def call(user: str) -> Any:
        bearer = {"Authorization": f"Bearer {create_session_token(user, deployment.org)}"}
        async with deployment.client(user, "member") as member:
            return await member.post(mission["live_path"], json={"tools": [ASK]}, headers=bearer)

    assert (await call("stranger")).status_code == 403
    opened = await call("olive")
    assert opened.status_code == 201, opened.text
    deployment.model.steps = [("say_and_call", "Asking first.", *CALL[1:]), DELIVER]
    caller = LiveCaller(deployment.app)
    ticket = opened.json()["ticket"]
    started = await caller.start(ticket)
    again = LiveCaller(deployment.app)
    again.send({"type": "start", "ticket": ticket})
    await again.next("closed")
    assert again.close_code == 4401, "a ticket starts one run, once"

    asked = await caller.next("tool.call")
    path = f"/v1/sessions/{started['session_id']}"
    async with deployment.client("olive", "member") as olive:
        assert (await olive.get(path)).status_code == 200
    async with deployment.client("stranger", "member") as stranger:
        assert (await stranger.get(path)).status_code in (403, 404)
    caller.send({"type": "tool.result", "call_id": asked["call_id"], "output": "yes"})
    await caller.next("run.completed")
    said = [f for f in caller.received if f["type"] == "event" and f["kind"] == "text"]
    assert "Asking first." in "".join(f["text"] for f in said)

    # Without a member behind the call there is nobody to open the session to.
    anonymous = await _open(deployment, LIVE)
    deployment.model.steps = [*deployment.model.steps, CALL]
    program = LiveCaller(deployment.app)
    welcome = await program.start((await _ticket(deployment, anonymous))["ticket"])
    assert "session_id" not in welcome
    program.send({"type": "cancel"})
    await program.next("run.completed")


async def test_a_planning_run_calls_only_the_tools_said_to_change_nothing(
    deployment: MissionDeployment,
) -> None:
    mission = await _open(deployment, LIVE, permission_mode="plan")
    look = {"name": "look", "description": "Reads the state.", "read_only": True}
    deployment.model.steps = [CALL, ("call", "mcp__caller__look", {}), DELIVER]
    caller = LiveCaller(deployment.app)
    opened = await _ticket(deployment, mission, tools=[ASK, look])
    await caller.start(opened["ticket"])
    asked = await caller.next("tool.call")
    assert asked["name"] == "look", "the tool that may change something never reached the caller"
    caller.send({"type": "tool.result", "call_id": asked["call_id"], "output": {"up": True}})
    await caller.next("run.completed")
    assert [f["name"] for f in caller.received if f["type"] == "tool.call"] == ["look"]


async def test_a_mission_switched_off_opens_no_live_run(deployment: MissionDeployment) -> None:
    mission = await _open(deployment, LIVE)
    async with deployment.client() as admin:
        off = await admin.patch(f"/v1/missions/{mission['id']}", json={"enabled": False})
        assert off.status_code == 200, off.text
        address = f"{mission['live_path']}/{mission['inbound_url_secret']}"
        assert (await admin.post(address, json={"tools": [ASK]})).status_code == 409
    assert LiveRunStore._MEMORY == {}


async def test_a_caller_that_is_gone_is_not_answered_for_before_its_turn_is_stopped(
    deployment: MissionDeployment, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The waiting tool looks at its call often: it must not find it given up before the Stop.
    monkeypatch.setattr(wake, "POLL_SECONDS", 0.05)
    mission = await _open(deployment, {**LIVE, "resume_minutes": 0})
    deployment.model.steps = [CALL]
    orchestrator = deployment.state.orchestrator
    cancel = orchestrator.cancel_turn

    async def slow_stop(session_id: str, **kwargs: Any) -> None:
        # A Stop that travels to another replica takes its time.
        await asyncio.sleep(0.5)
        await cancel(session_id, **kwargs)

    monkeypatch.setattr(orchestrator, "cancel_turn", slow_stop)
    caller = LiveCaller(deployment.app)
    run_id = (await caller.start((await _ticket(deployment, mission))["ticket"]))["run_id"]
    await caller.next("tool.call")
    await caller.leave()

    deadline = time.monotonic() + 12
    runs = RunStore(None)
    while (found := await runs.get(deployment.org, run_id)) is None or not found[0].finished_at:
        assert time.monotonic() < deadline, found
        await asyncio.sleep(0.1)
    assert len(deployment.model.requests) == 1, "the model was asked again for a caller who left"
    assert await LiveCallStore(None).open_of(deployment.org, run_id) == []


async def test_a_paused_run_does_not_go_on_as_an_owner_who_may_no_longer_write(
    deployment: MissionDeployment, monkeypatch: pytest.MonkeyPatch
) -> None:
    mission = await _open(deployment, LIVE, scope="user")
    deployment.model.steps = [CALL]
    caller = LiveCaller(deployment.app)
    first = await caller.start((await _ticket(deployment, mission))["ticket"])
    await caller.next("tool.call")
    await caller.leave()
    run_id = first["run_id"]
    await _until(lambda: LiveRunStore._MEMORY[run_id].state == "paused")
    await deployment.quiet()
    asked = len(deployment.model.requests)

    async def read_only(*_: Any) -> bool:
        return False

    monkeypatch.setattr(mission_owner, "member_may_write", read_only)
    back = LiveCaller(deployment.app)
    back.send({"type": "resume", "resume_token": first["resume_token"]})
    await back.next("closed")
    await deployment.quiet()

    assert back.close_code == 4401
    assert len(deployment.model.requests) == asked
    assert LiveRunStore._MEMORY[run_id].state == "paused"
