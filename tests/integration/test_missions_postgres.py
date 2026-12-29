"""Missions on real PostgreSQL: tenant isolation and exactly-once claiming (schedules and
delayed runs)."""

from __future__ import annotations

import asyncio
import os
import time
import uuid
from collections.abc import AsyncIterator
from dataclasses import replace

import pytest
from api.db.models import OrganizationModel, UserModel
from api.db.session import DatabaseSessionManager
from api.services.mission_admission import RunQueue
from api.services.mission_delayed import DelayedRunStore
from api.services.mission_records import RunStore
from api.services.missions import MissionStore
from api.services.run_credentials import (
    MAX_AGE_SECONDS,
    SWEEP_GRACE_SECONDS,
    RunCredentialStore,
)
from sqlalchemy import text

from specifications.interfaces.automation import Mission, MissionRun, MissionTrigger, TriggerEvent

TEST_DB_URL = os.getenv("TEST_DATABASE_URL", "")
ADMIN_DB_URL = os.getenv("ADMIN_DATABASE_URL", "")

pytestmark = pytest.mark.skipif(
    not (TEST_DB_URL and ADMIN_DB_URL), reason="TEST/ADMIN_DATABASE_URL not configured"
)


@pytest.fixture
async def managers() -> AsyncIterator[tuple[DatabaseSessionManager, DatabaseSessionManager]]:
    app_db, admin_db = DatabaseSessionManager(TEST_DB_URL), DatabaseSessionManager(ADMIN_DB_URL)
    yield app_db, admin_db
    await app_db.close()
    await admin_db.close()


async def _tenant(admin_db: DatabaseSessionManager) -> tuple[str, str]:
    suffix = uuid.uuid4().hex[:8]
    org, user = f"org_ms_{suffix}", f"user_ms_{suffix}"
    async with admin_db.session() as session:
        session.add(OrganizationModel(id=org, name=org, slug=org.replace("_", "-")))
        await session.flush()
        session.add(UserModel(id=user, org_id=org, email=f"{user}@x.test", name=user))
    return org, user


def _mission(org: str, user: str, name: str = "Nightly") -> Mission:
    return Mission(
        id="",
        org_id=org,
        name=name,
        instructions="Triage",
        scope="user",
        user_id=user,
        triggers=(MissionTrigger("schedule", schedule="0 3 * * *"),),
    )


async def test_missions_are_invisible_across_organizations(
    managers: tuple[DatabaseSessionManager, DatabaseSessionManager],
) -> None:
    app_db, admin_db = managers
    (org_a, user_a), (org_b, user_b) = await _tenant(admin_db), await _tenant(admin_db)
    store = MissionStore(app_db)
    created = await store.create(_mission(org_a, user_a), {})
    await store.create(_mission(org_b, user_b, "Other"), {})

    assert [m.id for m in await store.all_for(org_a)] == [created.id]
    assert await store.get(org_b, created.id) is None
    assert await store.delete(org_b, created.id) is False
    assert await store.delete(org_a, created.id) is True


async def test_replicas_racing_for_a_due_mission_start_it_once(
    managers: tuple[DatabaseSessionManager, DatabaseSessionManager],
) -> None:
    app_db, admin_db = managers
    org, user = await _tenant(admin_db)
    store = MissionStore(app_db)
    mission = await store.create(_mission(org, user), {})
    async with admin_db.session() as session:
        await session.execute(
            text("UPDATE missions SET next_run_at = :past WHERE id = :id"),
            {"past": int(time.time()) - 60, "id": mission.id},
        )

    batches = await asyncio.gather(*(store.claim_due(admin_db) for _ in range(6)))
    mine = [m for batch in batches for m in batch if m.id == mission.id]
    assert len(mine) == 1

    reread = await store.get(org, mission.id)
    assert reread is not None and reread.next_run_at is not None
    assert reread.next_run_at > time.time()
    assert not [m for m in await store.claim_due(admin_db) if m.id == mission.id]
    # A claimed occurrence nobody started is started later: by the next test's own scheduler.
    assert await store.delete(org, mission.id)


async def test_the_last_run_is_recorded_under_the_tenant(
    managers: tuple[DatabaseSessionManager, DatabaseSessionManager],
) -> None:
    app_db, admin_db = managers
    org, user = await _tenant(admin_db)
    store = MissionStore(app_db)
    mission = await store.create(_mission(org, user), {})
    await store.mark_run(org, mission.id, "session_abc", "started")
    reread = await store.get(org, mission.id)
    assert reread is not None
    assert (reread.last_session_id, reread.last_status) == ("session_abc", "started")


async def test_replicas_racing_for_a_due_delayed_run_start_it_once(
    managers: tuple[DatabaseSessionManager, DatabaseSessionManager],
) -> None:
    app_db, admin_db = managers
    org, user = await _tenant(admin_db)
    mission = await MissionStore(app_db).create(
        replace(_mission(org, user), triggers=(MissionTrigger("webhook", delay_minutes=60),)), {}
    )
    store = DelayedRunStore(app_db)
    event = TriggerEvent(source="webhook", body="omega", labels=("deploy",), trusted=True)
    due = await store.add(mission, event, user, int(time.time()) - 1)
    later = await store.add(mission, event, user, int(time.time()) + 3600)

    assert (await store.startable(admin_db))[(org, mission.id)] == [due.id]
    kept = await store.get(org, due.id)
    assert kept is not None and kept.event == event and kept.fallback_owner == user

    run = MissionRun(due.id, org, mission.id, "s", "webhook", started_at=int(time.time()))
    admitted = await asyncio.gather(
        *(
            RunQueue(app_db).admit(mission, run, event, {}, user, replaces=False, from_queue=True)
            for _ in range(6)
        )
    )
    assert sorted(a.status for a in admitted) == ["duplicate"] * 5 + ["started"]
    assert [r.id for r in await store.of_mission(org, mission.id)] == [later.id]


async def test_channels_bound_at_once_and_a_save_meanwhile_keep_every_binding(
    managers: tuple[DatabaseSessionManager, DatabaseSessionManager],
) -> None:
    from specifications.interfaces.automation import SlackBinding

    app_db, admin_db = managers
    org, user = await _tenant(admin_db)
    store = MissionStore(app_db)
    mission = await store.create(_mission(org, user), {})
    channels = [f"C{index}" for index in range(6)]

    async def bind(channel: str) -> None:
        # Each binding is its own replica's request: separate store, separate connection.
        await MissionStore(app_db).change_bindings(
            org, mission.id, lambda now: (*now, SlackBinding(channel=channel, bot_id="bot1"))
        )

    await asyncio.gather(
        *(bind(c) for c in channels), store.save(replace(mission, name="Renamed"), {})
    )

    stored = await store.get(org, mission.id)
    assert stored is not None and stored.name == "Renamed"
    assert sorted(b.channel for b in stored.slack_bindings) == channels
    assert await MissionStore(app_db).change_bindings("org_other", mission.id, lambda n: ()) is None


async def test_a_gate_mission_and_its_runs_notes_survive_the_database(
    managers: tuple[DatabaseSessionManager, DatabaseSessionManager],
) -> None:
    from api.services.mission_records import RunStore

    from specifications.interfaces.automation import Delivery, MissionRun, PreCheck, TriggerFilter

    app_db, admin_db = managers
    org, user = await _tenant(admin_db)
    store = MissionStore(app_db)
    gate = await store.create(
        replace(
            _mission(org, user, "Gate"),
            scope="org",
            user_id=None,
            mode="review",
            full_review=True,
            triggers=(MissionTrigger("github_pr", TriggerFilter(topics=("sandbox-internal",))),),
            deliveries=(Delivery("github_check", check_name="sandbox-review"),),
            pre_checks=(PreCheck("paths", "./paths.sh"),),
        ),
        {},
    )
    stored = await store.get(org, gate.id)
    assert stored is not None and stored.full_review and stored.pre_checks == gate.pre_checks
    assert stored.triggers[0].filter.topics == ("sandbox-internal",)
    assert [d.check_name for d in stored.deliveries if d.kind == "github_check"] == [
        "sandbox-review"
    ]

    runs = RunStore(app_db)
    run = MissionRun(
        id=f"run_{uuid.uuid4().hex[:8]}", org_id=org, mission_id=gate.id, session_id="s",
        source="github_pr", started_at=int(time.time()),
    )  # fmt: skip
    await runs.create(run, {"head_sha": "h1"})
    # The run's start and its turn each note their own key; neither erases the other.
    await asyncio.gather(
        runs.note(org, run.id, "check", {"id": 7}),
        runs.note(org, run.id, "pre_checks", [{"name": "paths", "exit_code": 0}]),
    )
    found = await runs.get(org, run.id)
    assert found is not None and found[1] == {
        "head_sha": "h1",
        "check": {"id": 7},
        "pre_checks": [{"name": "paths", "exit_code": 0}],
    }


async def test_the_sweep_keeps_the_credentials_of_runs_that_go_on_only(
    managers: tuple[DatabaseSessionManager, DatabaseSessionManager],
) -> None:
    app_db, admin_db = managers
    org, user = await _tenant(admin_db)
    mission = await MissionStore(app_db).create(
        replace(_mission(org, user), triggers=(MissionTrigger("webhook"),)), {}
    )
    store, runs = RunCredentialStore(app_db), RunStore(app_db)
    ids = {name: f"run_{name}_{org}" for name in ("running", "over", "waiting", "crashed")}
    for run_id in ids.values():
        await store.put(org, mission.id, run_id, {"crm": {"endpoint": "e", "values": {"k": "s"}}})
    for name in ("running", "over"):
        run = MissionRun(ids[name], org, mission.id, "s", "webhook", started_at=int(time.time()))
        await runs.create(run, {})
    await runs.finish(org, ids["over"], "delivered", [])
    event = TriggerEvent(source="webhook")
    await DelayedRunStore(app_db).add(mission, event, "", int(time.time()) + 60, ids["waiting"])

    async def kept(after: float) -> set[str]:
        await store.sweep(admin_db, now=time.time() + after)
        return {name for name, run_id in ids.items() if await store.get(org, run_id)}

    assert await kept(0) == set(ids), "a run may be about to start"
    assert await kept(SWEEP_GRACE_SECONDS + 5) == {"running", "waiting"}
    await store.move(org, ids["waiting"], ids["over"])
    assert await store.get(org, ids["waiting"]) == {} and await store.get(org, ids["over"])
    assert await kept(MAX_AGE_SECONDS + 5) == set()
