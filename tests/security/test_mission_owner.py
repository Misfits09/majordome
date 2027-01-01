"""Whose a mission is, checked when it runs and when it is saved: a personal mission runs only
while its owner may change things, and reports no check a ruleset could require."""

from __future__ import annotations

import os
import uuid
from collections.abc import AsyncIterator
from typing import Any

import pytest
from agent_core.tools import github_generic
from agent_core.tools.github_client import GithubError
from api.db.models import MissionModel, OrganizationModel, UserModel
from api.db.session import DatabaseSessionManager
from api.routers.admin_users import router as admin_users_router
from api.services import mission_delivery, trigger_intake
from api.services.github_events import deliver_repo_event
from api.services.github_watches import GithubWatchStore
from api.services.memberships import ensure_membership
from api.services.mission_checks import checks_refusal_of
from api.services.mission_delays import start_due_runs
from api.services.mission_records import RunStore
from api.services.mission_runs import start_run
from api.services.slack_link import ensure_chat_guest, ensure_slack_guest
from sqlalchemy import update

from specifications.interfaces.agent import GithubAccess
from specifications.interfaces.automation import Delivery, MissionTrigger, TriggerEvent
from specifications.interfaces.git import RepoEvent
from specifications.interfaces.session import SessionRecord, SessionSource
from tests.support.missions import MissionDeployment

TEST_DB_URL = os.getenv("TEST_DATABASE_URL", "")
ADMIN_DB_URL = os.getenv("ADMIN_DATABASE_URL", "")


@pytest.fixture
async def members() -> AsyncIterator[tuple[MissionDeployment, DatabaseSessionManager]]:
    """A deployment on PostgreSQL with an administrator and a member, Pat."""
    if not (TEST_DB_URL and ADMIN_DB_URL):
        pytest.skip("TEST/ADMIN_DATABASE_URL not configured")
    trigger_intake.reset_memory()
    db, admin = DatabaseSessionManager(TEST_DB_URL), DatabaseSessionManager(ADMIN_DB_URL)
    deployment = MissionDeployment(db)
    deployment.app.include_router(admin_users_router)
    org = deployment.org
    async with admin.session() as session:
        session.add(OrganizationModel(id=org, name=org, slug=org.replace("_", "-")))
        await session.flush()
        for name, role in (("boss", "owner"), ("pat", "member")):
            user = f"{name}_{org}"
            email = f"{user}@x.test"
            session.add(UserModel(id=user, org_id=org, email=email, name=name, role=role))
            await session.flush()
            await ensure_membership(session, user, org, role)
    yield deployment, admin
    await deployment.quiet()
    await db.close()
    await admin.close()


async def test_a_member_made_a_viewer_stops_running_their_missions_and_sessions(
    members: tuple[MissionDeployment, DatabaseSessionManager],
) -> None:
    deployment, admin = members
    org, pat = deployment.org, f"pat_{deployment.org}"
    mission = await deployment.mission(scope="user", user_id=pat, deliveries=())
    store = deployment.state.session_store
    await store.create_session(
        SessionRecord(f"s_{org}", org, pat, "Followed", source=SessionSource.WEB_UI)
    )
    watches = GithubWatchStore(deployment.state.db_manager)
    await watches.watch(org, f"s_{org}", "acme/app", pr_number=3, user_id=pat)

    async with deployment.client(f"boss_{org}", "owner") as boss:
        demoted = await boss.patch(f"/v1/admin/users/{pat}", json={"role": "viewer"})
    assert demoted.status_code == 200, demoted.text

    async with admin.session() as session:
        row = MissionModel
        await session.execute(update(row).where(row.id == mission.id).values(next_run_at=1))
    await deployment.state.mission_store.claim_due(admin)
    await start_due_runs(deployment.app, admin, patience=10)
    checks = RepoEvent(
        forge="github",
        kind="check_suite.completed",
        repo_full_name="acme/app",
        summary="CI failed.",
        pr_numbers=(3,),
        outcome="failure",
        trusted=True,
    )
    delivered = await deliver_repo_event(deployment.app, org, checks)
    await deployment.quiet()

    # The schedule claim and the waiting runs are every tenant's: only this one's count.
    assert not [r for r in deployment.model.requests if "CI failed." in str(r.messages)]
    assert await RunStore(deployment.state.db_manager).of_mission(org, mission.id) == []
    assert delivered.sessions == (f"s_{org}",) and delivered.taken_by == ()
    after = await deployment.state.mission_store.get(org, mission.id)
    assert after is not None and (after.enabled, after.last_status) == (
        False,
        "blocked: owner is read-only",
    )
    # Switched on again by someone else, its next run finds the role the same.
    await deployment.state.mission_store.switch(org, mission.id, True)
    again = TriggerEvent(source="webhook", title="again", trusted=True)
    outcome = await start_run(deployment.app, after, again)
    assert (outcome.status, outcome.run_id) == ("ignored", ""), outcome
    held = await deployment.state.mission_store.get(org, mission.id)
    assert held is not None and not held.enabled


def _gate(scope: str) -> dict[str, Any]:
    return {
        "name": f"Gate {uuid.uuid4().hex[:6]}",
        "scope": scope,
        "mode": "review",
        "triggers": [{"source": "github_pr"}],
        "deliveries": [{"kind": "github_check", "check_name": "sandbox-review"}],
    }


@pytest.fixture
async def deployment() -> AsyncIterator[MissionDeployment]:
    made = MissionDeployment()
    yield made
    await made.quiet()


async def test_only_a_shared_mission_may_report_a_check(
    deployment: MissionDeployment, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with deployment.client() as client:
        refused = await client.post("/v1/missions", json=_gate("user"))
        validated = await client.post("/v1/missions/validate", json=_gate("user"))
        shared = await client.post("/v1/missions/validate", json=_gate("org"))
        assert refused.status_code == 422 and "organization's mission" in refused.text
        assert [p["field"] for p in validated.json()["problems"]] == ["deliveries.0"]
        assert shared.json()["valid"], shared.text

        monkeypatch.setenv("MAJORDOME_PERSONAL_MISSION_CHECKS", "allow")
        allowed = await client.post("/v1/missions", json=_gate("user"))
        assert allowed.status_code == 200, allowed.text

    # A personal mission saved before the rule, or while it was off, reports nothing now.
    monkeypatch.delenv("MAJORDOME_PERSONAL_MISSION_CHECKS")

    async def no_app(*_: Any) -> Any:
        raise AssertionError("the organization's App was used for a personal mission")

    monkeypatch.setattr(mission_delivery, "_github_access", no_app)
    payload = {
        "mission": {"id": allowed.json()["id"], "name": "Gate"},
        "run": {"session_id": "s"},
        "item": {"source": "github_pr", "repository": "acme/app", "head_sha": "a" * 40},
        "target": {"check_name": "sandbox-review"},
        "output": {"conclusion": "success", "title": "t", "summary": "s"},
    }
    with pytest.raises(mission_delivery.DeliveryError, match="personal mission"):
        await mission_delivery._send_check(deployment.app, deployment.org, payload)
    mission = await deployment.state.mission_store.get(deployment.org, allowed.json()["id"])
    assert mission.deliveries[-1] == Delivery("github_check", check_name="sandbox-review")
    event = TriggerEvent(source="github_pr", repository="acme/app", number=1, head_sha="a" * 40)
    await mission_delivery.open_check_run(deployment.app, mission, event, "s", "run_1")
    assert MissionTrigger("github_pr") in mission.triggers


async def test_a_chat_guests_session_is_still_woken_by_a_review(
    members: tuple[MissionDeployment, DatabaseSessionManager],
) -> None:
    deployment, _ = members
    org, db = deployment.org, deployment.state.db_manager
    # A Slack channel's thread is the workspace guest's, a Teams one its asker's.
    owners = (
        await ensure_slack_guest(db, org, f"T{org}", None),
        await ensure_chat_guest(db, org, "teams", f"t{org}", "ada", "Ada"),
    )
    store = deployment.state.session_store
    watches = GithubWatchStore(db)
    threads = [f"s{number}_{org}" for number in range(len(owners))]
    for session_id, owner in zip(threads, owners, strict=True):
        await store.create_session(
            SessionRecord(session_id, org, owner, "Thread", source=SessionSource.SLACK)
        )
        await watches.watch(org, session_id, "acme/app", pr_number=3, user_id=owner)
    review = RepoEvent(
        forge="github",
        kind="pull_request_review.submitted",
        repo_full_name="acme/app",
        summary="A review asks for changes.",
        pr_numbers=(3,),
        outcome="changes_requested",
        trusted=True,
    )

    delivered = await deliver_repo_event(deployment.app, org, review)
    await deployment.quiet()

    assert sorted(delivered.taken_by) == threads


@pytest.mark.parametrize(
    "call",
    [
        {
            "method": "POST",
            "path": "/repos/acme/app/check-runs",
            "body": {"name": "sandbox-review", "conclusion": "success"},
        },
        {"method": "POST", "path": "/repos/acme/app/statuses/head111"},
    ],
)
async def test_a_personal_missions_session_writes_no_check_or_status(
    deployment: MissionDeployment, monkeypatch: pytest.MonkeyPatch, call: dict[str, Any]
) -> None:
    trigger_intake.reset_memory()
    sent: list[Any] = []

    async def reached(*args: Any, **_: Any) -> dict[str, Any]:
        sent.append(args)
        return {}

    monkeypatch.setattr(github_generic, "request", reached)
    monkeypatch.setattr(github_generic, "graphql", reached)
    mission = await deployment.mission(scope="user", user_id="pat", deliveries=())
    called = TriggerEvent(source="webhook", title="go", trusted=True)
    outcome = await start_run(deployment.app, mission, called)
    await deployment.quiet()
    record = await deployment.state.session_store.get_session(outcome.session_id)

    async def write() -> Any:
        # The organization's App, as for an owner who linked no account.
        access = GithubAccess("app-token", checks_refusal=checks_refusal_of(record.metadata))

        async def as_app(_repository: str) -> GithubAccess:
            return access

        return await github_generic.call(access, as_app, call)

    with pytest.raises(GithubError, match="one person's own mission"):
        await write()
    assert sent == []
    # A deployment that lets personal missions report checks lets their agent write them too.
    monkeypatch.setenv("MAJORDOME_PERSONAL_MISSION_CHECKS", "allow")
    await write()
    assert len(sent) == 1


async def test_an_administrator_never_writes_or_runs_what_runs_as_a_member(
    deployment: MissionDeployment,
) -> None:
    pat = f"pat_{deployment.org}"
    mission = await deployment.mission(scope="user", user_id=pat, deliveries=(Delivery("session"),))
    path = f"/v1/missions/{mission.id}"
    mine = {"name": "Mine", "instructions": "Other orders", "scope": "user"}

    async with deployment.client(f"boss_{deployment.org}", "owner") as boss:
        refused = [
            await boss.patch(path, json={"instructions": "Other orders"}),
            await boss.patch(path, json={"scope": "org", "instructions": "Other orders"}),
            await boss.patch(path, json={"enabled": True}),
            await boss.put(path, json=mine),
            await boss.post(f"{path}/run", json={}),
            await boss.post(f"{path}/runs/run_1/rerun", json={}),
            await boss.post(f"{path}/secrets/inbound"),
        ]
        off = await boss.patch(path, json={"enabled": False})
        held = await deployment.state.mission_store.get(deployment.org, mission.id)
        moved = await boss.patch(path, json={"scope": "org"})
        deleted = await boss.delete(path)
    await deployment.quiet()

    assert [r.status_code for r in refused] == [403] * len(refused), [r.text for r in refused]
    assert off.status_code == 200 and held is not None and not held.enabled
    assert (held.instructions, held.user_id) == ("Do it", pat)
    assert moved.status_code == 200, moved.text
    assert deleted.status_code == 200, deleted.text
    assert deployment.model.requests == []
