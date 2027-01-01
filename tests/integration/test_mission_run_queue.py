"""Which mission runs start, wait, are skipped or tried again: in memory and on PostgreSQL.

The real routes, turn engine and stores; the model is scripted and deliveries are recorded instead
of sent.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import os
import time
import uuid
from collections.abc import AsyncIterator
from dataclasses import replace
from typing import Any

import httpx
import pytest
from api.auth.session_manager import create_session_token
from api.db.models import (
    MissionDelayedRunModel,
    MissionDeliveryModel,
    MissionModel,
    MissionRunModel,
    OrganizationModel,
    UserModel,
)
from api.db.session import DatabaseSessionManager
from api.routers.webhooks import router as webhooks_router
from api.services import mission_delivery, mission_runs, mission_settling, trigger_intake
from api.services.audit import RetentionPolicy, RetentionSweeper
from api.services.built_in_missions import ensure_built_in
from api.services.mission_control import cancel_run
from api.services.mission_delayed import DelayedRunStore
from api.services.mission_delays import start_due_runs
from api.services.mission_delivery import complete_run
from api.services.mission_records import RunStore
from api.services.mission_runs import RunOutcome, start_run
from api.services.mission_settling import settle_ended_runs
from api.services.missions import MissionStore, service_member_id
from api.services.run_credentials import RunCredentialStore
from api.services.settings import save_org_config
from api.services.trigger_intake import receive_trigger_event
from sqlalchemy import select, update

from specifications.interfaces.automation import (
    Delivery,
    Mission,
    MissionRun,
    MissionTrigger,
    TriggerAccess,
    TriggerEvent,
)
from specifications.interfaces.session import RESTRICTED_KEY, SessionRecord
from tests.support.missions import WEBHOOK_SECRET, MissionDeployment

TEST_DB_URL = os.getenv("TEST_DATABASE_URL", "")
ADMIN_DB_URL = os.getenv("ADMIN_DATABASE_URL", "")
needs_db = pytest.mark.skipif(
    not (TEST_DB_URL and ADMIN_DB_URL), reason="TEST/ADMIN_DATABASE_URL not configured"
)


class Deployment(MissionDeployment):
    """``MissionDeployment`` with what the tests ask of its runs, wherever they are kept."""

    admin: DatabaseSessionManager | None = None
    # Set: the agent's steps wait for it.
    gate: asyncio.Event | None = None
    working = 0
    most_at_once = 0

    @property
    def db(self) -> Any:
        return self.state.db_manager

    async def runs(self, mission: Mission) -> list[MissionRun]:
        """Oldest first."""
        return (await RunStore(self.db).of_mission(self.org, mission.id))[::-1]

    async def waiting(self, mission: Mission) -> list[Any]:
        return await DelayedRunStore(self.db).of_mission(self.org, mission.id)

    async def settled(
        self, mission: Mission, count: int, seconds: float = 60.0
    ) -> list[MissionRun]:
        """Once the mission has ``count`` runs that are over and none waits."""
        deadline = time.monotonic() + seconds
        while True:
            runs = await self.runs(mission)
            over = [r for r in runs if r.status not in ("running", "paused")]
            if len(over) == count == len(runs) and not await self.waiting(mission):
                await self.quiet()
                return runs
            assert time.monotonic() < deadline, [(r.id, r.status, r.error) for r in runs]
            await asyncio.sleep(0.05)

    async def due_now(self, mission: Mission) -> None:
        """The time a waiting run waits for has come."""
        if self.db is None:
            for run in await self.waiting(mission):
                DelayedRunStore._MEMORY[run.id] = replace(run, due_at=0)
            return
        async with self.db.session(tenant_org_id=self.org) as session:
            row = MissionDelayedRunModel
            await session.execute(update(row).where(row.mission_id == mission.id).values(due_at=0))


def _forget() -> None:
    RunStore._MEMORY.clear()
    DelayedRunStore._MEMORY.clear()
    RunCredentialStore._MEMORY.clear()
    mission_delivery.reset_memory()
    trigger_intake.reset_memory()


@pytest.fixture(params=["memory", pytest.param("postgres", marks=needs_db)])
async def deployment(request: pytest.FixtureRequest) -> AsyncIterator[Deployment]:
    _forget()
    if request.param == "memory":
        made = Deployment()
    else:
        db = DatabaseSessionManager(TEST_DB_URL)
        made = Deployment(db)
        made.admin = DatabaseSessionManager(ADMIN_DB_URL)
        async with made.admin.session() as session:
            session.add(OrganizationModel(id=made.org, name=made.org, slug=made.org))
            await session.flush()
            session.add(
                UserModel(
                    id=f"boss_{made.org}", org_id=made.org, email=f"{made.org}@x.test", name="Boss"
                )
            )
    made.app.include_router(webhooks_router)
    answer = made.model.chat_stream

    async def gated(model_request: Any) -> Any:
        if made.gate is not None and model_request.tools:
            made.working += 1
            made.most_at_once = max(made.most_at_once, made.working)
            try:
                await made.gate.wait()
            finally:
                made.working -= 1
        async for chunk in answer(model_request):
            yield chunk

    made.model.chat_stream = gated  # type: ignore[method-assign]
    yield made
    if made.gate is not None:
        made.gate.set()
    await made.quiet()
    await asyncio.sleep(0.1)
    if made.admin is not None:
        await made.db.close()
        await made.admin.close()
    _forget()


@pytest.fixture
def posted(deployment: Deployment, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """What this deployment's missions posted in chat, in order."""
    sent: list[str] = []

    async def chat(_app: Any, org: str, payload: dict[str, Any]) -> None:
        if org == deployment.org:
            sent.append(payload["output"]["text"])

    monkeypatch.setitem(mission_delivery._SENDERS, "chat", chat)
    return sent


def _boss(deployment: Deployment) -> httpx.AsyncClient:
    return deployment.client(f"boss_{deployment.org}")


def _comment(body: str, number: int = 7) -> TriggerEvent:
    return TriggerEvent(
        source="github_issue_comment", repository="acme/api", number=number, title="Fix it",
        body=body, actor="grace", trusted=True, mentions_agent=True,
        delivery_id=uuid.uuid4().hex, url="https://github.com/acme/api/issues/7",
    )  # fmt: skip


ON_COMMENTS = {"triggers": (MissionTrigger("github_issue_comment"),)}
SCHEDULED = TriggerEvent(source="schedule", title="Nightly", body="Go", trusted=True)


def _answers(*texts: str) -> list[Any]:
    """Each run hands over its result and ends."""
    steps: list[Any] = []
    for text in texts:
        steps += [("call", "deliver", {"output": {"chat": {"text": text}}}), ("say", "Done.")]
    return steps


def _fails_once(owner: Any, name: str, monkeypatch: pytest.MonkeyPatch, times: int = 1) -> None:
    works, left = getattr(owner, name), times

    async def flaky(*args: Any, **kwargs: Any) -> Any:
        nonlocal left
        if left > 0:
            left -= 1
            raise RuntimeError("the database went away\n[SQL: secret-statement]")
        return await works(*args, **kwargs)

    monkeypatch.setattr(owner, name, flaky)


# -- one item, one run at a time ---------------------------------------------------------------


async def test_a_second_event_on_an_item_waits_and_both_results_are_sent_once(
    deployment: Deployment, posted: list[str]
) -> None:
    mission = await deployment.mission(**ON_COMMENTS)
    deployment.model.steps = _answers("answer one", "answer two", "answer three")
    deployment.gate = asyncio.Event()

    first = await start_run(deployment.app, mission, _comment("one"), "grace")
    second = await start_run(deployment.app, mission, _comment("two"), "grace")
    third = await start_run(deployment.app, mission, _comment("three"), "grace")
    assert [first.status, second.status, third.status] == ["created", "queued", "queued"]
    async with _boss(deployment) as boss:
        listed = (await boss.get(f"/v1/missions/{mission.id}/runs")).json()
    assert [r["status"] for r in listed] == ["queued", "queued", "running"]
    assert {r["id"] for r in listed} == {first.run_id, second.run_id, third.run_id}

    deployment.gate.set()
    runs = await deployment.settled(mission, 3)
    assert posted == ["answer one", "answer two", "answer three"]
    assert {r.status for r in runs} == {"delivered"}
    assert len({r.session_id for r in runs}) == 1


async def test_cancelling_the_current_run_lets_the_one_that_waits_work(
    deployment: Deployment, posted: list[str]
) -> None:
    mission = await deployment.mission(**ON_COMMENTS)
    deployment.gate = asyncio.Event()
    first = await start_run(deployment.app, mission, _comment("one"), "grace")
    second = await start_run(deployment.app, mission, _comment("two"), "grace")
    deployment.model.steps = _answers("answer two")

    assert await cancel_run(deployment.app, mission, first.run_id, "Not needed.")
    deployment.gate.set()
    runs = {r.id: r.status for r in await deployment.settled(mission, 2)}

    assert runs == {first.run_id: "cancelled", second.run_id: "delivered"}
    assert posted == ["answer two"]


async def test_events_at_once_on_a_new_item_all_lead_to_a_run(
    deployment: Deployment, posted: list[str]
) -> None:
    mission = await deployment.mission(**ON_COMMENTS)
    deployment.model.steps = _answers(*(f"answer {n}" for n in range(6)))
    outcomes = await asyncio.gather(
        *(
            receive_trigger_event(deployment.app, _comment(f"c{n}"), deployment.org)
            for n in range(6)
        )
    )
    assert sorted(o.status for o in outcomes) == ["created", *["queued"] * 5]
    runs = await deployment.settled(mission, 6)
    assert {r.status for r in runs} == {"delivered"} and len(posted) == 6


@pytest.mark.parametrize("built_in", [True, False])
async def test_events_at_once_by_someone_new_all_start_at_once(
    deployment: Deployment, monkeypatch: pytest.MonkeyPatch, built_in: bool
) -> None:
    """Several issues labelled in one go: the first runs also make the member they run as."""
    if not built_in:
        await deployment.mission(**ON_COMMENTS, deliveries=(Delivery("session"),))
    author = f"new{uuid.uuid4().hex[:8]}"
    events = [
        replace(_comment("@majordome go", number), actor=author, repository=f"acme/{author}")
        for number in range(1, 6)
    ]
    together, identity = asyncio.Barrier(len(events)), mission_runs.run_identity

    async def at_once(*args: Any) -> str:
        await together.wait()
        return await identity(*args)

    monkeypatch.setattr(mission_runs, "run_identity", at_once)
    outcomes = await asyncio.gather(
        *(receive_trigger_event(deployment.app, event, deployment.org) for event in events)
    )
    await deployment.quiet()
    assert [(o.status, o.reason) for o in outcomes] == [("created", "")] * 5


async def test_a_run_ended_while_it_was_starting_starts_no_turn(
    deployment: Deployment, monkeypatch: pytest.MonkeyPatch
) -> None:
    mission = await deployment.mission(**ON_COMMENTS)
    opening = mission_runs.open_check_run

    async def cancelled_meanwhile(*args: Any) -> None:
        await opening(*args)
        assert await cancel_run(deployment.app, mission, args[-1], "Not needed.")

    monkeypatch.setattr(mission_runs, "open_check_run", cancelled_meanwhile)
    outcome = await start_run(deployment.app, mission, _comment("one"), "grace")
    await deployment.quiet()

    assert outcome.status == "ignored" and deployment.model.requests == []
    assert [r.status for r in await deployment.runs(mission)] == ["cancelled"]


# -- how many at once ----------------------------------------------------------------------------


@pytest.mark.setting("governance.mission_concurrent_runs")
async def test_a_burst_of_calls_runs_as_many_at_once_as_the_mission_may(
    deployment: Deployment,
) -> None:
    await save_org_config(
        deployment.db, deployment.org, "governance", {"mission_concurrent_runs": 2}, []
    )
    trigger = MissionTrigger("webhook", access=TriggerAccess(mode="url_secret"))
    mission = await deployment.mission(triggers=(trigger,), deliveries=(Delivery("session"),))
    deployment.gate = asyncio.Event()
    event = TriggerEvent(source="webhook", title="Alert", body="disk", trusted=True)
    statuses = [(await start_run(deployment.app, mission, event)).status for _ in range(9)]
    assert statuses == ["created"] * 2 + ["queued"] * 7

    deadline = time.monotonic() + 5
    while deployment.working < 2:
        assert time.monotonic() < deadline
        await asyncio.sleep(0.02)
    await start_due_runs(deployment.app, deployment.admin)
    assert deployment.working == 2, "a round of the scheduler starts none beyond the limit"
    deployment.gate.set()
    runs = await deployment.settled(mission, 9)
    assert deployment.most_at_once == 2 and {r.status for r in runs} == {"completed"}


async def test_a_schedule_is_skipped_while_its_previous_run_works(deployment: Deployment) -> None:
    mission = await deployment.mission(deliveries=(Delivery("session"),))
    store: MissionStore = deployment.state.mission_store
    deployment.gate = asyncio.Event()

    async def fire() -> None:
        moment = (await store.get(deployment.org, mission.id)).next_run_at  # type: ignore[union-attr]
        claimed = await store.claim_due(deployment.admin, moment)
        assert mission.id in [m.id for m in claimed]
        await deployment.due_now(mission)
        await start_due_runs(deployment.app, deployment.admin)

    await fire()
    await fire()
    runs = await deployment.runs(mission)
    assert sorted(r.status for r in runs) == ["running", "skipped"]
    skipped = next(r for r in runs if r.status == "skipped")
    assert "still working" in str(skipped.error)
    # Another trigger's event is not a schedule: it runs beside it.
    asked = replace(SCHEDULED, source="api")
    assert (await start_run(deployment.app, mission, asked)).status == "created"

    # Nor is a person running the skipped one again.
    async with _boss(deployment) as boss:
        again = await boss.post(f"/v1/missions/{mission.id}/runs/{skipped.id}/rerun")
    assert again.json()["status"] == "created", again.text

    deployment.gate.set()
    await deployment.settled(mission, 4)
    await fire()
    assert sorted(r.status for r in await deployment.settled(mission, 5)) == [
        *["completed"] * 4,
        "skipped",
    ]


# -- a start that fails -------------------------------------------------------------------------


@pytest.mark.parametrize("breaks", ["create_session", "accept"])
async def test_a_schedule_that_cannot_start_says_why_and_is_tried_again(
    deployment: Deployment, monkeypatch: pytest.MonkeyPatch, breaks: str
) -> None:
    mission = await deployment.mission(deliveries=(Delivery("session"),))
    store: MissionStore = deployment.state.mission_store
    if breaks == "accept":
        _fails_once(mission_runs, "start_turn", monkeypatch)
    else:
        _fails_once(deployment.state.session_store, "create_session", monkeypatch)
    await store.claim_due(deployment.admin, mission.next_run_at)
    await deployment.due_now(mission)
    await start_due_runs(deployment.app, deployment.admin)

    [failed] = await deployment.runs(mission)
    assert failed.status == "postponed" and "the database went away" in str(failed.error)
    assert "secret-statement" not in str(failed.error)
    assert failed.session_id == "", "no empty session is left behind"
    async with _boss(deployment) as boss:
        listed = (await boss.get(f"/v1/missions/{mission.id}/runs")).json()
    assert [r["status"] for r in listed] == ["scheduled", "postponed"]

    await deployment.due_now(mission)
    await start_due_runs(deployment.app, deployment.admin)
    runs = await deployment.settled(mission, 2)
    assert sorted(r.status for r in runs) == ["completed", "postponed"]


async def test_a_schedule_that_never_starts_ends_as_failed_with_an_alert(
    deployment: Deployment, monkeypatch: pytest.MonkeyPatch
) -> None:
    alerts: list[str] = []

    async def alert(_app: Any, _mission: Any, _run: Any, error: str, _kind: Any) -> bool:
        alerts.append(error)
        return True

    monkeypatch.setattr(mission_delivery, "alert_owner", alert)
    mission = await deployment.mission(deliveries=(Delivery("session"),))
    _fails_once(deployment.state.session_store, "create_session", monkeypatch, times=99)
    await deployment.state.mission_store.claim_due(deployment.admin, mission.next_run_at)
    for _ in range(6):
        await deployment.due_now(mission)
        await start_due_runs(deployment.app, deployment.admin)
        # A round leaves alone what the end of the run before is starting already.
        await deployment.quiet()

    runs = await deployment.runs(mission)
    assert sorted(r.status for r in runs) == ["failed", "postponed", "postponed", "postponed"]
    assert await deployment.waiting(mission) == [] and len(alerts) == 1


async def test_one_waiting_run_that_cannot_be_read_does_not_hold_the_others(
    deployment: Deployment, monkeypatch: pytest.MonkeyPatch
) -> None:
    trigger = MissionTrigger("webhook", delay_minutes=5)
    missions = [
        await deployment.mission(triggers=(trigger,), deliveries=(Delivery("session"),))
        for _ in range(2)
    ]
    event = TriggerEvent(source="webhook", title="t", trusted=True)
    for mission in missions:
        await DelayedRunStore(deployment.db).add(mission, event, "", 1)
    _fails_once(deployment.state.mission_store, "get", monkeypatch)
    await start_due_runs(deployment.app, deployment.admin)
    assert sorted([len(await deployment.waiting(m)) for m in missions]) == [0, 1]
    await start_due_runs(deployment.app, deployment.admin)
    for mission in missions:
        await deployment.settled(mission, 1)


async def test_a_run_whose_server_stopped_while_starting_it_is_started_again(
    deployment: Deployment, monkeypatch: pytest.MonkeyPatch, posted: list[str]
) -> None:
    mission = await deployment.mission(
        **ON_COMMENTS,
    )
    deployment.model.steps = _answers("late answer")

    async def stops(*_: Any, **__: Any) -> RunOutcome:
        raise asyncio.CancelledError

    with monkeypatch.context() as patched:
        patched.setattr(mission_runs, "_launch", stops)
        with pytest.raises(asyncio.CancelledError):
            await start_run(deployment.app, mission, _comment("one"), "grace", retry="platform")
    [run] = await deployment.runs(mission)
    # A start may take minutes: the sweep leaves it alone, then takes it up.
    monkeypatch.setattr(mission_settling, "SETTLE_AFTER_SECONDS", -1)
    await settle_ended_runs(deployment.app, deployment.admin)
    assert (await deployment.runs(mission))[0].status == "running"
    monkeypatch.setattr(mission_settling, "START_SECONDS", -1)
    await settle_ended_runs(deployment.app, deployment.admin)
    assert (await deployment.runs(mission))[0].status == "postponed"
    await deployment.due_now(mission)
    await start_due_runs(deployment.app, deployment.admin)
    runs = {r.id: r.status for r in await deployment.settled(mission, 2)}
    assert runs.pop(run.id) == "postponed" and list(runs.values()) == ["delivered"]


# -- calls and events are taken once their run has started ------------------------------------------


async def test_a_call_whose_run_could_not_start_can_be_sent_again(
    deployment: Deployment, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with _boss(deployment) as boss:
        body = {
            "name": "Alerts", "scope": "org", "deliveries": [{"kind": "session"}],
            "triggers": [{"source": "webhook"}],
        }  # fmt: skip
        created = (await boss.post("/v1/missions", json=body)).json()
    mission = await deployment.state.mission_store.get(deployment.org, created["id"])
    raw = json.dumps({"alert": "disk"}).encode()
    transport = httpx.ASGITransport(app=deployment.app, raise_app_exceptions=False)
    now = int(time.time())

    async def call(key: str = "job-1", at: int = 0) -> httpx.Response:
        stamp = str(now + at)
        signed = hmac.new(
            created["inbound_secret"].encode(), f"{stamp}.".encode() + raw, hashlib.sha256
        )
        headers = {
            "X-Majordome-Timestamp": stamp, "Idempotency-Key": key,
            "X-Majordome-Signature": f"sha256={signed.hexdigest()}",
        }  # fmt: skip
        async with httpx.AsyncClient(transport=transport, base_url="http://api") as anyone:
            return await anyone.post(created["inbound_path"], content=raw, headers=headers)

    _fails_once(deployment.state.session_store, "create_session", monkeypatch)
    assert (await call()).status_code == 500
    [failed] = await deployment.runs(mission)
    assert failed.status == "failed" and "could not start" in str(failed.error)

    again = (await call()).json()
    assert again["status"] == "created" and again["run_id"] == failed.id
    [run] = await deployment.settled(mission, 1)
    assert run.status == "completed"
    repeated = (await call(at=1)).json()
    assert (repeated["status"], repeated["run_id"]) == ("duplicate", run.id)
    # The same signed call under another key is a copy: it starts nothing, and takes no key.
    copied = (await call(key="job-2")).json()
    assert (copied["status"], copied["run_id"]) == ("duplicate", "")
    assert (await call(key="job-2", at=2)).json()["status"] == "created"
    await deployment.settled(mission, 2)


@pytest.mark.parametrize("mode", ["signature", "member"])
async def test_a_call_taken_before_the_upgrade_is_still_the_same_one(
    deployment: Deployment, mode: str
) -> None:
    """Up to 0.19 an ``Idempotency-Key`` was remembered without the member who used it."""
    boss = f"boss_{deployment.org}"
    async with _boss(deployment) as admin:
        body = {
            "name": "Alerts", "scope": "org", "deliveries": [{"kind": "session"}],
            "triggers": [{"source": "webhook", "access": {"mode": mode}}],
        }  # fmt: skip
        created = (await admin.post("/v1/missions", json=body)).json()
    mission = await deployment.state.mission_store.get(deployment.org, created["id"])
    digest = hashlib.sha256(f"{mission.id}:key:job-1".encode()).hexdigest()
    earlier = f"run_{digest[:24]}"
    assert await trigger_intake.claim_delivery(
        deployment.db, deployment.org, "webhook", f"{mission.id}:{digest}"
    )
    asked = replace(SCHEDULED, source="webhook", caller_user_id=boss if mode == "member" else "")
    assert (await start_run(deployment.app, mission, asked, run_id=earlier)).status == "created"
    await deployment.settled(mission, 1)

    async def call(member: str) -> dict[str, Any]:
        stamp = str(int(time.time()))
        secret = (created["inbound_secret"] or "").encode()
        signed = hmac.new(secret, f"{stamp}.{{}}".encode(), hashlib.sha256).hexdigest()
        headers = {
            "Idempotency-Key": "job-1", "X-Majordome-Timestamp": stamp,
            "X-Majordome-Signature": f"sha256={signed}",
            "Authorization": f"Bearer {create_session_token(member, deployment.org)}",
        }  # fmt: skip
        transport = httpx.ASGITransport(app=deployment.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://api") as anyone:
            answer = await anyone.post(created["inbound_path"], content=b"{}", headers=headers)
            return dict(answer.json())

    retried = await call(boss)
    assert (retried["status"], retried["run_id"]) == ("duplicate", earlier)
    if mode == "member":
        assert (await call("eve"))["status"] == "created", "another member's call"
        await deployment.settled(mission, 2)


async def test_one_mission_that_fails_keeps_no_other_from_an_event(
    deployment: Deployment, monkeypatch: pytest.MonkeyPatch
) -> None:
    first = await deployment.mission(name="First", **ON_COMMENTS)
    second = await deployment.mission(name="Second", **ON_COMMENTS)
    deployment.model.steps = _answers("a", "b")
    event = _comment("please")
    # What fails here is before anything is recorded: only the forge can send the event again.
    _fails_once(deployment.state.session_store, "get_session", monkeypatch)
    with pytest.raises(RuntimeError):
        await receive_trigger_event(deployment.app, event, deployment.org)
    counts = [len(await deployment.runs(m)) for m in (first, second)]
    assert sorted(counts) == [0, 1]

    await receive_trigger_event(deployment.app, event, deployment.org)
    for mission in (first, second):
        assert len(await deployment.settled(mission, 1)) == 1
    again = await receive_trigger_event(deployment.app, event, deployment.org)
    assert again.status == "duplicate"


async def test_a_delivery_whose_server_stopped_is_taken_again_and_starts_one_run(
    deployment: Deployment, monkeypatch: pytest.MonkeyPatch, posted: list[str]
) -> None:
    mission = await deployment.mission(**ON_COMMENTS)
    deployment.model.steps = _answers("once")
    event = _comment("please")

    async def stopped(*_: Any) -> None:
        return None

    with monkeypatch.context() as patched:  # The claim is never settled.
        patched.setattr(trigger_intake, "settle_delivery", stopped)
        assert (await receive_trigger_event(deployment.app, event, deployment.org)).run_id
    await deployment.settled(mission, 1)
    soon = await receive_trigger_event(deployment.app, event, deployment.org)
    assert soon.status == "duplicate" and not soon.run_id
    monkeypatch.setattr(trigger_intake, "STALE_START_SECONDS", -1)
    late = await receive_trigger_event(deployment.app, event, deployment.org)
    assert late.status == "duplicate" and late.run_id == (await deployment.runs(mission))[0].id
    assert posted == ["once"]


# -- the built-in mission ------------------------------------------------------------------------


def _labelled(deployment: Deployment, number: int, label: str = "ai-fix") -> dict[str, Any]:
    payload = json.dumps(
        {
            "action": "labeled",
            "label": {"name": label},
            "issue": {
                "number": number, "title": "Broken test", "body": "It fails.",
                "labels": [{"name": label}], "user": {"login": "grace"},
                "author_association": "MEMBER", "html_url": f"https://github.com/a/b/issues/{number}",
            },
            "repository": {"full_name": "acme/api"},
            "sender": {"login": "grace"},
        }
    ).encode()  # fmt: skip
    signature = hmac.new(WEBHOOK_SECRET.encode(), payload, hashlib.sha256).hexdigest()
    headers = {
        "x-github-event": "issues", "x-hub-signature-256": f"sha256={signature}",
        "x-github-delivery": uuid.uuid4().hex, "content-type": "application/json",
    }  # fmt: skip
    return {"content": payload, "headers": headers}


async def test_the_built_in_mission_runs_is_listed_and_can_be_switched_off(
    deployment: Deployment, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MAJORDOME_WEBHOOK_ORG_ID", deployment.org)
    async with _boss(deployment) as boss:
        address = next(r.path for r in webhooks_router.routes if "github" in getattr(r, "path", ""))
        both = await asyncio.gather(
            *(boss.post(address, **_labelled(deployment, n)) for n in (3, 4))
        )
        assert [r.json().get("status") for r in both] == ["created", "created"], both[0].text
        [listed] = (await boss.get("/v1/missions")).json()
        mission = await deployment.state.mission_store.get(deployment.org, listed["id"])
        runs = await deployment.settled(mission, 2)
        assert {r.status for r in runs} == {"completed"}
        session = await deployment.state.session_store.get_session(
            runs[0].session_id, deployment.org
        )
        assert session.conversation_history[-1].content == "All done."
        assert session.tenant_user_id == "gh_grace", "it runs as the event's author"

        path = f"/v1/missions/{listed['id']}"
        assert (await boss.delete(path)).status_code == 409
        assert (await boss.patch(path, json={"enabled": False})).status_code == 200
        ignored = await boss.post(address, **_labelled(deployment, 5))
        assert ignored.json()["status"] == "ignored"
        assert (await boss.patch(path, json={"enabled": True})).status_code == 200
        # The deployment's label changes: the mission follows it, unless someone changed it.
        monkeypatch.setenv("GITHUB_TRIGGER_LABEL", "bot")
        event = TriggerEvent(
            source="github_issue_label", repository="acme/api", number=9, labels=("bot",),
            trusted=True, actor="grace",
        )  # fmt: skip
        assert (await receive_trigger_event(deployment.app, event)).status == "created"
        assert (await boss.get(path)).json()["name"] == "Issues labelled bot"
        await deployment.settled(mission, 3)


async def test_the_built_in_mission_follows_its_administrators_triggers(
    deployment: Deployment, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MAJORDOME_WEBHOOK_ORG_ID", deployment.org)
    async with _boss(deployment) as boss:
        address = next(r.path for r in webhooks_router.routes if "github" in getattr(r, "path", ""))

        async def label(number: int, name: str) -> str:
            sent = await boss.post(address, **_labelled(deployment, number, name))
            return str(sent.json()["status"])

        assert await label(3, "ai-fix") == "created"
        [listed] = (await boss.get("/v1/missions")).json()
        path = f"/v1/missions/{listed['id']}"
        # Saving the page without touching the triggers leaves them the deployment's.
        kept = {k: listed[k] for k in ("name", "scope", "triggers", "deliveries", "github_write")}
        saved = await boss.put(path, json={**kept, "instructions": "Be brief."})
        assert saved.status_code == 200, saved.text
        monkeypatch.setenv("GITHUB_TRIGGER_LABEL", "bot")
        assert await label(4, "bot") == "created"

        triggers = (await boss.get(path)).json()["triggers"]
        for trigger in triggers:
            trigger["filter"]["labels"] = ["autofix"] if trigger["filter"]["labels"] else []
        assert (await boss.patch(path, json={"triggers": triggers})).status_code == 200
        assert await label(5, "autofix") == "created"
        assert await label(6, "bot") == "ignored"
        assert (await boss.get(path)).json()["triggers"] == triggers
        mission = await deployment.state.mission_store.get(deployment.org, listed["id"])
        assert mission.instructions == "Be brief."
        await deployment.settled(mission, 3)


async def test_the_built_in_mission_started_without_an_author_has_an_owner(
    deployment: Deployment,
) -> None:
    mission = await ensure_built_in(deployment.state.mission_store, deployment.org)
    async with _boss(deployment) as boss:
        by_hand = (await boss.post(f"/v1/missions/{mission.id}/run", json={})).json()
        await deployment.settled(mission, 1)
    # A schedule an administrator gave it.
    scheduled = await start_run(deployment.app, mission, SCHEDULED)
    await deployment.settled(mission, 2)
    owners = [
        (await deployment.state.session_store.get_session(started, deployment.org)).tenant_user_id
        for started in (by_hand["session_id"], scheduled.session_id)
    ]
    assert owners == [f"boss_{deployment.org}", service_member_id(mission.id)]


def _push(repository: str, sha: str) -> TriggerEvent:
    return TriggerEvent(
        source="github_pr", repository=repository, number=7, title="Change", head_sha=sha,
        base_branch="main", actor="grace", trusted=True, delivery_id=uuid.uuid4().hex,
        action="synchronize",
    )  # fmt: skip


async def test_a_postponed_review_never_takes_over_from_a_newer_commits_review(
    deployment: Deployment, monkeypatch: pytest.MonkeyPatch
) -> None:
    mission = await deployment.mission(
        mode="review",
        triggers=(MissionTrigger("github_pr"),),
        deliveries=(Delivery("github_check", check_name="gate"),),
    )
    repository = f"acme/{uuid.uuid4().hex[:8]}"
    _fails_once(deployment.state.session_store, "create_session", monkeypatch)
    deployment.gate = asyncio.Event()

    older = await start_run(deployment.app, mission, _push(repository, "a" * 40), retry="platform")
    newer = await start_run(deployment.app, mission, _push(repository, "b" * 40))
    assert (older.status, newer.status) == ("scheduled", "created")
    await deployment.due_now(mission)
    await start_due_runs(deployment.app, deployment.admin)

    runs = {r.id: r for r in await deployment.runs(mission)}
    assert runs[newer.run_id].status == "running"
    assert runs[older.run_id].status == "skipped"
    assert "newer commit" in str(runs[older.run_id].error)
    assert await deployment.waiting(mission) == []


async def test_a_mission_that_changed_owner_works_in_a_session_of_its_new_identity(
    deployment: Deployment,
) -> None:
    boss = f"boss_{deployment.org}"
    mission = await deployment.mission(
        **ON_COMMENTS, scope="user", user_id=boss, deliveries=(Delivery("session"),)
    )
    first = await start_run(deployment.app, mission, _comment("one"), "grace")
    await deployment.quiet()
    moved = await deployment.state.mission_store.save(
        replace(mission, scope="org", user_id=None, run_as=""), lambda _m, kept: kept
    )

    second = await start_run(deployment.app, moved, _comment("two"), "grace")
    await deployment.quiet()
    third = await start_run(deployment.app, moved, _comment("three"), "grace")
    await deployment.quiet()

    assert second.status == "created" and second.session_id != first.session_id
    assert (third.status, third.session_id) == ("resumed", second.session_id)
    sessions = deployment.state.session_store
    held = await sessions.get_session(second.session_id, deployment.org)
    assert held is not None and held.tenant_user_id == service_member_id(mission.id)


async def test_an_items_earlier_session_is_carried_on_by_its_organization_only(
    deployment: Deployment,
) -> None:
    """Sessions of the built-in mission did not name their organization in their id."""
    other = f"{deployment.org}_other"
    repository = f"acme/{uuid.uuid4().hex[:8]}"
    earlier = f"gh_{repository.replace('/', '_')}_7"
    if deployment.admin is not None:
        async with deployment.admin.session() as session:
            session.add(OrganizationModel(id=other, name=other, slug=other))
    await deployment.state.session_store.create_session(
        SessionRecord(earlier, deployment.org, f"boss_{deployment.org}", "Earlier work")
    )
    event = replace(_comment("@majordome go on"), repository=repository, labels=("ai-fix",))

    ours = await receive_trigger_event(deployment.app, event, deployment.org)
    theirs = await receive_trigger_event(deployment.app, event, other)
    await deployment.quiet()

    assert (ours.status, ours.session_id) == ("resumed", earlier)
    assert theirs.status == "created" and theirs.session_id not in ("", earlier)


async def test_every_run_is_reachable_page_by_page_and_by_status(deployment: Deployment) -> None:
    mission = await deployment.mission(deliveries=(Delivery("session"),))
    store = RunStore(deployment.db)
    for n in range(120):  # Many in the same second, as a burst of events makes them.
        run = MissionRun(
            f"r{n:03}_{deployment.org}", deployment.org, mission.id, "s", "api",
            status="failed" if n % 40 == 0 else "completed", started_at=1000 + n // 30,
            finished_at=2000,
        )  # fmt: skip
        await store.create(run, {})
    path, seen = f"/v1/missions/{mission.id}/runs", list[str]()
    async with _boss(deployment) as boss:
        while page := (await boss.get(path, params={"before": seen[-1] if seen else ""})).json():
            assert len(page) <= 50
            seen += [r["id"] for r in page]
        assert len(seen) == 120 == len(set(seen))
        failed = (await boss.get(path, params={"status": ["failed", "delivery_failed"]})).json()
        assert [r["id"].split("_")[0] for r in failed] == ["r080", "r040", "r000"]
        assert (await boss.get(path, params={"before": "run_of_another"})).json() == []
        assert (await boss.get(path, params={"status": "nonsense"})).status_code == 422


# -- edits ------------------------------------------------------------------------------------------


async def test_an_edit_keeps_what_it_did_not_change(
    deployment: Deployment, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A page opened before the mission fired, was switched off or got a new secret saves over it."""
    store: MissionStore = deployment.state.mission_store
    async with _boss(deployment) as boss:
        body = {
            "name": "Nightly", "scope": "org", "deliveries": [{"kind": "session"}],
            "triggers": [{"source": "schedule", "schedule": "0 3 * * *"}, {"source": "webhook"}],
        }  # fmt: skip
        made = await boss.post("/v1/missions", json=body)
        assert made.status_code in (200, 201), made.text
        path, mission_id = f"/v1/missions/{made.json()['id']}", made.json()["id"]
        before = await store.get(deployment.org, mission_id)
        assert before is not None and before.next_run_at

        saves = store.save
        meanwhile: list[Any] = []
        rotated = await store.secrets(deployment.org, mission_id)
        first = dict(rotated)

        async def slow(*args: Any, **kwargs: Any) -> Any:
            """The edit has read the mission; the rest happens before it writes."""
            if meanwhile:
                await meanwhile.pop()()
            return await saves(*args, **kwargs)

        async def fires() -> None:
            await store.claim_due(deployment.admin, before.next_run_at)

        async def is_switched_off_and_gets_a_secret() -> None:
            assert (await boss.patch(path, json={"enabled": False})).status_code == 200
            assert (await boss.post(f"{path}/secrets/inbound")).status_code == 200
            rotated.update(await store.secrets(deployment.org, mission_id))

        monkeypatch.setattr(store, "save", slow)
        meanwhile.append(fires)
        assert (await boss.patch(path, json={"instructions": "Be kind."})).status_code == 200
        kept = await store.get(deployment.org, mission_id)
        assert kept is not None and (kept.next_run_at or 0) > before.next_run_at, "it fires once"

        meanwhile.append(is_switched_off_and_gets_a_secret)
        edited = await boss.patch(path, json={"instructions": "Be brief."})
        assert edited.status_code == 200 and edited.json()["instructions"] == "Be brief."
        assert not meanwhile and edited.json()["enabled"] is False
        kept = await store.get(deployment.org, mission_id)
        assert kept is not None and kept.next_run_at is None
        assert await store.secrets(deployment.org, mission_id) == rotated != first

        # The form's whole save, which says nothing about being on.
        assert (await boss.put(path, json={**body, "name": "Renamed"})).status_code == 200
        kept = await store.get(deployment.org, mission_id)
        assert kept is not None and (kept.name, kept.enabled) == ("Renamed", False)


async def test_a_mission_whose_schedule_is_no_longer_accepted_can_be_switched_off_and_never_storms(
    deployment: Deployment,
) -> None:
    mission = await deployment.mission(deliveries=(Delivery("session"),))
    store: MissionStore = deployment.state.mission_store
    never = (replace(mission.triggers[0], schedule="0 9 30 2 *"),)
    if deployment.admin is None:
        stored, secrets = store._memory[mission.id]
        store._memory[mission.id] = (replace(stored, triggers=never), secrets)
    else:
        async with deployment.admin.session() as session:
            row = await session.get(MissionModel, mission.id)
            row.triggers = [{**row.triggers[0], "schedule": "0 9 30 2 *"}]

    now = mission.next_run_at or 0
    claimed = [await store.claim_due(deployment.admin, now + minute * 60) for minute in range(5)]
    assert sum(m.id == mission.id for batch in claimed for m in batch) <= 1, "once, not each minute"
    held = await store.get(deployment.org, mission.id)
    assert held is not None and held.enabled, "nobody switched it off"

    async with _boss(deployment) as boss:
        path = f"/v1/missions/{mission.id}"
        off = await boss.patch(path, json={"enabled": False})
        assert off.status_code == 200 and off.json()["enabled"] is False
        refused = await boss.patch(path, json={"enabled": True})
        assert refused.status_code == 422, refused.text


# -- deleting, delivering, forgetting ------------------------------------------------------------


async def test_deleting_a_mission_stops_its_run_and_frees_its_session(
    deployment: Deployment,
) -> None:
    mission = await deployment.mission(**ON_COMMENTS)
    deployment.gate = asyncio.Event()
    running = await start_run(deployment.app, mission, _comment("one"), "grace")
    await start_run(deployment.app, mission, _comment("two"), "grace")
    sessions = deployment.state.session_store

    def restrict(record: SessionRecord) -> None:
        record.metadata = {**record.metadata, RESTRICTED_KEY: {"readers": [], "running": True}}

    await sessions.mutate_session(running.session_id, deployment.org, restrict)
    deadline = time.monotonic() + 5
    while not deployment.working:
        assert time.monotonic() < deadline
        await asyncio.sleep(0.02)
    deployment.model.steps = [("call", "list_dir", {"path": "."})] * 4
    async with _boss(deployment) as boss:
        assert (await boss.delete(f"/v1/missions/{mission.id}")).status_code == 200
    deployment.gate.set()
    await deployment.quiet()

    assert deployment.model.requests == [], "the agent was stopped before its first answer"
    record = await sessions.get_session(running.session_id, deployment.org)
    assert record.metadata[RESTRICTED_KEY]["running"] is False
    assert await deployment.waiting(mission) == [] and await deployment.runs(mission) == (
        [] if deployment.db else await deployment.runs(mission)
    )


async def test_a_run_settled_again_after_its_server_stopped_sends_its_result_once(
    deployment: Deployment, posted: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    mission = await deployment.mission(**ON_COMMENTS)
    deployment.model.steps = _answers("the result")
    finish = RunStore.finish

    async def stops(*_: Any, **__: Any) -> None:
        raise asyncio.CancelledError

    monkeypatch.setattr(RunStore, "finish", stops)
    outcome = await start_run(deployment.app, mission, _comment("one"), "grace")
    deadline = time.monotonic() + 5
    while not posted:
        assert time.monotonic() < deadline
        await asyncio.sleep(0.02)
    await deployment.quiet()
    monkeypatch.setattr(RunStore, "finish", finish)

    assert await complete_run(deployment.app, deployment.org, outcome.run_id) == "delivered"
    await mission_delivery.retry_due(deployment.app, deployment.admin)
    assert posted == ["the result"]


async def test_deliveries_that_hang_hold_up_only_their_organization(
    deployment: Deployment, monkeypatch: pytest.MonkeyPatch
) -> None:
    good = f"{deployment.org}_good"
    served, hangs = asyncio.Event(), asyncio.Event()

    async def chat(_app: Any, org: str, _payload: dict[str, Any]) -> None:
        if org == good:
            served.set()
        else:
            await hangs.wait()

    monkeypatch.setitem(mission_delivery._SENDERS, "chat", chat)
    await _queued_deliveries(deployment, deployment.org, 20)
    await _queued_deliveries(deployment, good, 1)
    started = time.monotonic()
    await mission_delivery.retry_due(deployment.app, deployment.admin, patience=0.5)
    assert served.is_set() and time.monotonic() - started < 3
    hangs.set()
    await asyncio.sleep(0.3)


async def _queued_deliveries(deployment: Deployment, org: str, count: int) -> None:
    now = int(time.time())
    rows = [
        {
            "id": f"mdl_{uuid.uuid4().hex[:16]}", "org_id": org, "run_id": f"run_{org}",
            "kind": "chat", "payload": {}, "status": "pending", "attempts": 1,
            "next_attempt_at": now - 100 + n, "last_error": "", "created_at": now,
        }
        for n in range(count)
    ]  # fmt: skip
    if deployment.admin is None:
        mission_delivery._memory.update({r["id"]: r for r in rows})
        return
    async with deployment.admin.session() as session:
        if await session.get(OrganizationModel, org) is None:
            session.add(OrganizationModel(id=org, name=org, slug=org))
            await session.flush()
        session.add(MissionModel(id=f"m_{org}", org_id=org, name="m", created_at=0, updated_at=0))
        await session.flush()
        run = {"mission_id": f"m_{org}", "session_id": "s", "source": "api", "started_at": now}
        session.add(MissionRunModel(id=f"run_{org}", org_id=org, status="completed", **run))
        await session.flush()
        session.add_all([MissionDeliveryModel(**r) for r in rows])


@needs_db
@pytest.mark.setting("governance.mission_run_retention_days")
async def test_finished_runs_go_with_the_sessions_or_after_their_own_window() -> None:
    db, admin = DatabaseSessionManager(TEST_DB_URL), DatabaseSessionManager(ADMIN_DB_URL)
    now, day = int(time.time()), 86400
    windows: dict[str, dict[str, Any]] = {
        "short": {"session_retention_days": 30},
        "default": {},
        "kept": {"mission_run_retention_days": 0},
    }
    orgs = {name: f"org_{name}_{uuid.uuid4().hex[:8]}" for name in windows}
    async with admin.session() as session:
        for org in orgs.values():
            session.add(OrganizationModel(id=org, name=org, slug=org))
            await session.flush()
            session.add(
                MissionModel(id=f"m_{org}", org_id=org, name="m", created_at=0, updated_at=0)
            )
            await session.flush()
            for age, status in (
                (40, "delivered"),
                (100, "failed"),
                (100, "running"),
                (1, "failed"),
            ):
                over = None if status == "running" else now - age * day
                run_id = f"{status}{age}_{org}"
                session.add(
                    MissionRunModel(
                        id=run_id,
                        org_id=org,
                        mission_id=f"m_{org}",
                        session_id="s",
                        source="api",
                        status=status,
                        started_at=now - age * day,
                        finished_at=over,
                    )
                )
                await session.flush()
                session.add(
                    MissionDeliveryModel(
                        id=f"d_{run_id}",
                        org_id=org,
                        run_id=run_id,
                        kind="chat",
                        next_attempt_at=0,
                        created_at=now - age * day,
                        status="failed",
                    )
                )

    async def policy(org: str) -> RetentionPolicy:
        name = next((n for n, o in orgs.items() if o == org), "")
        return RetentionPolicy.from_settings(windows[name]) if name else RetentionPolicy()

    try:
        await RetentionSweeper(admin, policy).sweep(now)
        for name, left in {
            "short": {"running100", "failed1"},
            "default": {"running100", "failed1", "delivered40"},
            "kept": {"running100", "failed1", "delivered40", "failed100"},
        }.items():
            async with db.session(tenant_org_id=orgs[name]) as session:
                runs = set(await session.scalars(select(MissionRunModel.id)))
                deliveries = set(await session.scalars(select(MissionDeliveryModel.id)))
            assert {r.split("_")[0] for r in runs} == left, name
            assert deliveries == {f"d_{r}" for r in runs}
    finally:
        await db.close()
        await admin.close()
