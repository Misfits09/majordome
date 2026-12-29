"""A delivery's last word reaches its run, and its owner: retries happen long after the run ended."""

from __future__ import annotations

import json
import os
from collections.abc import AsyncIterator
from dataclasses import replace
from typing import Any

import pytest
from api.db.models import MissionDeliveryModel, OrganizationModel, UserModel
from api.db.session import DatabaseSessionManager
from api.services import mission_alerts, mission_delivery, trigger_intake
from api.services.mission_records import RunStore
from api.services.mission_runs import start_run
from sqlalchemy import select, update

from specifications.interfaces.automation import Delivery, Mission, MissionRun, TriggerEvent
from tests.support.missions import MissionDeployment

TEST_DB_URL = os.getenv("TEST_DATABASE_URL", "")
ADMIN_DB_URL = os.getenv("ADMIN_DATABASE_URL", "")
needs_db = pytest.mark.skipif(
    not (TEST_DB_URL and ADMIN_DB_URL), reason="TEST/ADMIN_DATABASE_URL not configured"
)


@pytest.fixture(params=["memory", pytest.param("postgres", marks=needs_db)])
async def deployment(request: pytest.FixtureRequest) -> AsyncIterator[MissionDeployment]:
    trigger_intake.reset_memory()
    mission_delivery.reset_memory()
    RunStore._MEMORY.clear()
    if request.param == "memory":
        made, admin = MissionDeployment(), None
    else:
        db, admin = DatabaseSessionManager(TEST_DB_URL), DatabaseSessionManager(ADMIN_DB_URL)
        made = MissionDeployment(db)
        async with admin.session() as session:
            session.add(OrganizationModel(id=made.org, name=made.org, slug=made.org))
            await session.flush()
            session.add(
                UserModel(
                    id=f"boss_{made.org}", org_id=made.org, email=f"{made.org}@x.test", name="Boss"
                )
            )
    yield made
    await made.quiet()
    if admin is not None:
        await made.state.db_manager.close()
        await admin.close()


class Receiver:
    """The webhook's other end: answers ``down`` with 503."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.down = True
        self.got: list[tuple[dict[str, str], dict[str, Any]]] = []
        monkeypatch.setattr(mission_delivery, "safe_post", self.post)

    async def post(
        self, url: str, *, content: bytes, headers: dict[str, str], **_: Any
    ) -> tuple[int, str]:
        self.got.append((headers, json.loads(content)))
        return (503 if self.down else 200), ""


@pytest.fixture
def alerts(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    said: list[str] = []

    async def told(app: Any, mission: Mission, run: MissionRun, error: str, kind: str) -> bool:
        if text := await mission_alerts.alert_text(app, mission, run, error, kind):
            said.append(text)
        return bool(text)

    monkeypatch.setattr(mission_delivery, "alert_owner", told)
    return said


async def _ran(deployment: MissionDeployment, mission: Mission) -> MissionRun:
    event = TriggerEvent(source="webhook", title="go", trusted=True, actor="grace")
    outcome = await start_run(deployment.app, mission, event)
    assert outcome.status == "created", outcome
    # The run settles itself when its turn ends: the webhook does not answer yet.
    await deployment.quiet()
    return await _run(deployment, outcome.run_id)


async def _run(deployment: MissionDeployment, run_id: str) -> MissionRun:
    found = await RunStore(deployment.state.db_manager).get(deployment.org, run_id)
    assert found is not None
    return found[0]


async def _retry(deployment: MissionDeployment, run: MissionRun) -> str:
    """The retry's time has come."""
    row_id = mission_delivery.delivery_id_of(run.id, "webhook")
    db = deployment.state.db_manager
    if db is None:
        mission_delivery._memory[row_id]["next_attempt_at"] = 0
    else:
        async with db.session(tenant_org_id=deployment.org) as session:
            row = MissionDeliveryModel
            await session.execute(update(row).where(row.id == row_id).values(next_attempt_at=0))
            assert await session.scalar(select(row.id).where(row.id == row_id))
    return await mission_delivery.attempt(deployment.app, deployment.org, row_id)


async def _hooked(deployment: MissionDeployment) -> Mission:
    mission = await deployment.mission(
        deliveries=(Delivery("webhook", url="https://hooks.example.test/x", optional=False),),
    )
    stored = mission_delivery._cipher.encrypt("obviously-invented-signing-secret")
    store = deployment.state.mission_store
    await store._change(
        deployment.org, mission.id, ("secrets",), lambda held, _: (held, {"webhook": stored})
    )
    return mission


@pytest.fixture(autouse=True)
def delivered_by_the_agent(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every run hands ``deliver`` the same result."""
    monkeypatch.setattr(mission_delivery, "output_of", lambda *_: {"webhook": {"summary": "done"}})


async def test_a_late_success_marks_the_run_delivered(
    deployment: MissionDeployment, monkeypatch: pytest.MonkeyPatch, alerts: list[str]
) -> None:
    receiver = Receiver(monkeypatch)
    mission = await _hooked(deployment)
    run = await _ran(deployment, mission)
    assert [d["status"] for d in run.deliveries] == ["pending"]

    receiver.down = False
    assert await _retry(deployment, run) == "delivered"

    after = await _run(deployment, run.id)
    assert (after.status, after.deliveries[0]["status"]) == ("delivered", "delivered")
    assert after.finished_at == run.finished_at
    held = await deployment.state.mission_store.get(deployment.org, mission.id)
    assert held is not None and held.last_status == "delivered" and alerts == []
    first, second = receiver.got
    assert first[0]["X-Majordome-Delivery"] == second[0]["X-Majordome-Delivery"]
    assert first[0]["X-Majordome-Delivery"].startswith("mdl_")
    assert set(second[1]) == {"mission", "run", "item", "output"}
    assert second[1]["item"]["actor"] == "grace"
    assert set(second[1]["item"]) <= {
        "source", "repository", "number", "key", "url", "head_sha", "actor"
    }  # fmt: skip


async def test_a_lost_result_fails_the_run_and_tells_its_owner_once(
    deployment: MissionDeployment, monkeypatch: pytest.MonkeyPatch, alerts: list[str]
) -> None:
    Receiver(monkeypatch)
    mission = await _hooked(deployment)
    for _ in range(2):
        run = await _ran(deployment, mission)
        statuses = [await _retry(deployment, run) for _ in range(5)]
        assert statuses == ["pending"] * 4 + ["failed"]
        after = await _run(deployment, run.id)
        assert (after.status, after.deliveries[0]["status"]) == ("delivery_failed", "failed")
        assert "503" in after.deliveries[0]["error"]
        held = await deployment.state.mission_store.get(deployment.org, mission.id)
        assert held is not None and held.last_status == "delivery_failed"
        mission = replace(mission, updated_at=held.updated_at)

    (alert,) = alerts
    assert "not delivered" in alert and "503" in alert
