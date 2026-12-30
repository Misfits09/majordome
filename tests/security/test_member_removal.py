"""A person who is removed from an organization: nothing of theirs opens it any more, nothing works
for them, and what they made stays with the organization. Only PostgreSQL keeps members."""

from __future__ import annotations

import asyncio
import json
import os
import time
import uuid
from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest
from api.auth.api_tokens import ApiTokens
from api.auth.roles import clear_role_cache
from api.auth.session_manager import create_session_token
from api.db.models import (
    ApiTokenModel,
    CustomSkillModel,
    FormerMemberModel,
    McpServerEntityModel,
    MembershipModel,
    MissionModel,
    OrganizationModel,
    ProviderCredentialModel,
    SessionGoalModel,
    SessionQueuedMessageModel,
    SessionWaitModel,
    UserCredentialModel,
    UserModel,
)
from api.db.session import DatabaseSessionManager
from api.db.store import PostgresSessionStore
from api.main import app
from api.routers.admin_users import router as admin_users_router
from api.services import former_members as former_members_service
from api.services.harness import runners
from api.services.memberships import accept_invite, create_invite, ensure_membership
from api.services.mission_calls import SIGNING_SECRET, URL_SECRET, new_secret
from api.services.mission_records import RunStore
from api.services.mission_runs import start_run
from api.services.queued_messages import QueuedMessageStore
from api.turns.tasks import start_turn_on_session
from sqlalchemy import func, select

from specifications.interfaces.automation import MissionTrigger, TriggerEvent
from specifications.interfaces.session import RESTRICTED_KEY, SessionRecord, SessionSource
from tests.support.missions import MissionDeployment
from tests.support.rls import assert_cannot_write_into, assert_isolated

pytestmark = pytest.mark.skipif(not os.getenv("TEST_DATABASE_URL"), reason="needs PostgreSQL")

NOW = int(time.time())


class Org:
    """An organization of its own with an owner, an administrator and Pat, a member."""

    def __init__(self, db: DatabaseSessionManager) -> None:
        self.db, self.id = db, f"org_leave_{uuid.uuid4().hex[:8]}"
        self.owner, self.admin, self.pat = (f"{n}_{self.id}" for n in ("own", "adm", "pat"))

    async def add(self, *rows: Any) -> None:
        async with self.db.session(tenant_org_id=self.id) as session:
            for row in rows:
                session.add(row)
                await session.flush()

    async def person(self, user_id: str, role: str) -> None:
        async with self.db.session(tenant_org_id=self.id) as session:
            email = f"{user_id}@x.test"
            session.add(UserModel(id=user_id, org_id=self.id, email=email, name=user_id[:3]))
            await session.flush()
            await ensure_membership(session, user_id, self.id, role)

    async def one(self, statement: Any) -> Any:
        async with self.db.session(tenant_org_id=self.id) as session:
            return await session.scalar(statement)

    def cookie(self, user_id: str, role: str) -> dict[str, str]:
        token = create_session_token(user_id, self.id, f"{user_id}@x.test", roles=[role])
        return {"Authorization": f"Bearer {token}"}


@pytest.fixture
async def org() -> AsyncIterator[Org]:
    db = DatabaseSessionManager(os.environ["TEST_DATABASE_URL"])
    made = Org(db)
    await made.add(OrganizationModel(id=made.id, name="Leaving", slug=made.id.replace("_", "-")))
    for user_id, role in ((made.owner, "owner"), (made.admin, "admin"), (made.pat, "member")):
        await made.person(user_id, role)
    clear_role_cache()
    yield made
    await db.close()


@pytest.fixture
async def api(org: Org, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[httpx.AsyncClient]:
    """The real application's routes and middleware, on this test's database connection."""
    monkeypatch.setenv("DEV_AUTH_BYPASS", "false")
    monkeypatch.setattr(app.state, "db_manager", org.db, raising=False)
    monkeypatch.setattr(app.state, "session_store", PostgresSessionStore(org.db), raising=False)
    deployment = MissionDeployment(org.db, org=org.id)
    for name in ("orchestrator", "event_bus", "wait_store", "mission_store"):
        monkeypatch.setattr(app.state, name, getattr(deployment.state, name), raising=False)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://api") as client:
        yield client
    await deployment.quiet()


async def test_everything_that_opened_the_organization_stops_working(
    org: Org, api: httpx.AsyncClient
) -> None:
    pat, boss = org.cookie(org.pat, "member"), org.cookie(org.owner, "owner")
    tokens = ApiTokens(org.db)
    _, script = await tokens.create(org.id, org.pat, "script", 30)
    _, guest = await tokens.create_guest(org.id, "Status page", 30, created_by=org.pat)
    _, others = await tokens.create_guest(org.id, "Kept", 30, created_by=org.owner)
    _, runner = await runners.create_runner(org.db, org.id, org.pat, "laptop")
    server = f"mcp_{org.id}"
    await org.add(
        UserCredentialModel(
            id=f"uc_{org.id}",
            user_id=org.pat,
            org_id=org.id,
            provider="github",
            encrypted_secret="invented",
        ),
        ProviderCredentialModel(
            id=f"pc_{org.id}",
            org_id=org.id,
            owner_kind="member",
            owner_user_id=org.pat,
            label="mine",
            provider="openai",
            encrypted_secret="invented",
            key_fingerprint="inv",
        ),
        McpServerEntityModel(
            id=server,
            org_id=org.id,
            user_id=org.pat,
            scope="user",
            name="Notes",
            endpoint_or_command="https://notes.test/mcp",
            encrypted_auth={"token": "invented"},
        ),
    )
    await create_invite(org.db, org.id, f"{org.pat}@x.test", "admin", org.owner, 7)
    ways_in = (pat, {"Authorization": f"Bearer {script}"}, {"Authorization": f"Bearer {guest}"})
    for way in ways_in:
        assert (await api.get("/v1/agents", headers=way)).status_code in (200, 403)

    removed = await api.delete(f"/v1/admin/users/{org.pat}", headers=boss)

    assert removed.status_code == 200, removed.text
    told = removed.json()
    assert (told["guest_tokens"], told["runners"], told["still_working"]) == (
        ["Status page"],
        1,
        [],
    )
    for way in ways_in:
        assert (await api.get("/v1/agents", headers=way)).status_code == 401
    assert await runners.authenticate(org.db, runner) is None
    assert await tokens.authenticate(others) is not None, "someone else's guest token"
    for model, column in (
        (ApiTokenModel, ApiTokenModel.user_id),
        (UserCredentialModel, UserCredentialModel.user_id),
        (ProviderCredentialModel, ProviderCredentialModel.owner_user_id),
        (MembershipModel, MembershipModel.user_id),
    ):
        assert await org.one(select(func.count()).select_from(model).where(column == org.pat)) == 0
    kept = select(McpServerEntityModel).where(McpServerEntityModel.id == server)
    assert (await org.one(kept)).encrypted_auth == {}
    invites = (await api.get("/v1/admin/invites", headers=boss)).json()["invites"]
    assert invites == [], "a link they held would have opened it again"

    # Whatever was created while they were being removed is as useless.
    _, late = await tokens.create(org.id, org.pat, "late", 30)
    _, late_runner = await runners.create_runner(org.db, org.id, org.pat, "late")
    assert await tokens.authenticate(late) is None
    assert await runners.authenticate(org.db, late_runner) is None


async def test_who_may_remove_whom_and_an_owner_always_stays(
    org: Org, api: httpx.AsyncClient
) -> None:
    owner, admin = org.cookie(org.owner, "owner"), org.cookie(org.admin, "admin")
    member = org.cookie(org.pat, "member")

    async def remove(who: str, by: dict[str, str]) -> int:
        return (await api.delete(f"/v1/admin/users/{who}", headers=by)).status_code

    assert await remove(org.admin, member) == 403
    assert await remove(org.owner, admin) == 403, "an administrator does not remove an owner"
    assert await remove(org.owner, owner) == 409, "nobody removes themselves"
    assert await remove("nobody", owner) == 404
    guest = f"slack:T1:{org.id}"
    await org.add(UserModel(id=guest, org_id=org.id, email=f"{guest}@g.invalid", name="G"))
    assert await remove(guest, owner) == 404, "a guest is not a member"
    for path in ("", f"/{org.pat}"):
        refused = await api.get(f"/v1/admin/former-members{path}", headers=member)
        assert refused.status_code == 403
    give = {"to_user_id": org.pat}
    refused = await api.post("/v1/admin/former-members/x/transfer", json=give, headers=member)
    assert refused.status_code == 403
    present = await api.get(f"/v1/admin/former-members/{org.pat}", headers=owner)
    assert present.status_code == 404, "what a member owns is not listed"
    mine = await api.post(
        f"/v1/admin/former-members/{org.pat}/transfer",
        json={"to_user_id": org.admin},
        headers=owner,
    )
    assert mine.status_code == 404

    # Two owners, each removing the other at the same moment.
    second = f"two_{org.id}"
    await org.person(second, "owner")
    answers = await asyncio.gather(
        remove(second, owner), remove(org.owner, org.cookie(second, "owner"))
    )
    assert sorted(answers) in ([200, 401], [200, 403]), answers
    owners = (
        select(func.count()).select_from(MembershipModel).where(MembershipModel.role == "owner")
    )
    assert await org.one(owners.where(MembershipModel.org_id == org.id)) == 1


async def test_a_member_from_before_memberships_can_be_removed(
    org: Org, api: httpx.AsyncClient
) -> None:
    old = f"old_{org.id}"
    await org.add(UserModel(id=old, org_id=org.id, email=f"{old}@x.test", name="Old", role="owner"))
    way = org.cookie(old, "owner")
    assert (await api.get("/v1/agents", headers=way)).status_code == 200

    owner = org.cookie(org.owner, "owner")
    assert (await api.delete(f"/v1/admin/users/{old}", headers=owner)).status_code == 200
    assert (await api.get("/v1/agents", headers=way)).status_code == 401


async def test_what_they_made_is_read_and_handed_over(org: Org, api: httpx.AsyncClient) -> None:
    pat, boss = org.cookie(org.pat, "member"), org.cookie(org.owner, "owner")
    store = PostgresSessionStore(org.db)
    session_id, private = f"s_{org.id}", f"p_{org.id}"
    await store.create_session(SessionRecord(session_id, org.id, org.pat, "Migration"))
    restricted = {RESTRICTED_KEY: {"readers": [org.pat], "running": False}}
    await store.create_session(
        SessionRecord(private, org.id, org.pat, "Private", metadata=restricted)
    )
    agent = {
        "id": f"agent_{org.id}",
        "name": "Reviewer",
        "role_title": "Reviewer",
        "system_prompt": "Read every line twice.",
        "scope": "user",
    }
    made = await api.post("/v1/agents", json=agent, headers=pat)
    assert made.status_code == 200, made.text
    skill = {"org_id": org.id, "scope": "user", "description": "", "body": "x"}
    await org.add(
        *(
            CustomSkillModel(id=f"{who[:3]}k_{org.id}", user_id=who, name="deploy", **skill)
            for who in (org.pat, org.admin)
        )
    )
    assert (await api.delete(f"/v1/admin/users/{org.pat}", headers=boss)).status_code == 200

    [left] = (await api.get("/v1/admin/former-members", headers=boss)).json()["former_members"]
    owned = {kind: count for kind, count in left["owns"].items() if count}
    assert (left["id"], left["role"], owned) == (
        org.pat,
        "member",
        {"sessions": 1, "agents": 1, "skills": 1},
    )
    detail = await api.get(f"/v1/admin/former-members/{org.pat}", headers=boss)
    objects = {(o["kind"], o["name"]): o["instructions"] for o in detail.json()["objects"]}
    assert objects == {
        ("sessions", "Migration"): "",
        ("agents", "Reviewer"): "Read every line twice.",
        ("skills", "deploy"): "",
    }
    assert (await api.get(f"/v1/sessions/{session_id}", headers=boss)).status_code == 200

    viewer = f"vie_{org.id}"
    await org.person(viewer, "viewer")
    path = f"/v1/admin/former-members/{org.pat}/transfer"
    for refused in (viewer, org.pat, "nobody"):
        answer = await api.post(path, json={"to_user_id": refused}, headers=boss)
        assert answer.status_code == 422, refused
    given = await api.post(path, json={"to_user_id": org.admin}, headers=boss)
    assert given.status_code == 200, given.text

    record = await store.get_session(session_id, org.id)
    assert record is not None and record.tenant_user_id == org.admin
    untouched = await store.get_session(private, org.id)
    assert untouched is not None and untouched.tenant_user_id == org.pat, "its readers' alone"
    agents = (await api.get("/v1/agents", headers=org.cookie(org.admin, "admin"))).json()
    assert made.json()["id"] in json.dumps(agents)
    async with org.db.session(tenant_org_id=org.id) as session:
        names = await session.scalars(
            select(CustomSkillModel.name).where(CustomSkillModel.user_id == org.admin)
        )
        assert sorted(names) == ["deploy", "deploy-2"]


async def test_only_an_invitation_brings_them_back(org: Org, api: httpx.AsyncClient) -> None:
    pat, boss = org.cookie(org.pat, "member"), org.cookie(org.owner, "owner")
    assert (await api.delete(f"/v1/admin/users/{org.pat}", headers=boss)).status_code == 200
    again = await api.delete(f"/v1/admin/users/{org.pat}", headers=boss)
    assert again.status_code == 200, "asked again, it stops what a failure left"

    _, token = await create_invite(org.db, org.id, f"{org.pat}@x.test", "viewer", org.owner, 7)
    joined = await accept_invite(org.db, token, org.pat, f"{org.pat}@x.test")

    assert joined.role == "viewer", "the invitation's role, not the one they had"
    clear_role_cache()
    assert (await api.get("/v1/agents", headers=pat)).status_code == 401, "an older sign-in"
    assert (await former_members_service.former_members(org.db, org.id)) == []


async def test_what_works_for_them_stops_and_nothing_starts_again(org: Org) -> None:
    deployment = MissionDeployment(org.db, org=org.id)
    deployment.app.include_router(admin_users_router)
    state, store = deployment.state, deployment.state.session_store
    reached, answering = asyncio.Event(), asyncio.Event()
    script = deployment.model.chat_stream

    async def slow(request: Any) -> Any:
        if request.tools:
            reached.set()
            await answering.wait()
        async for chunk in script(request):
            yield chunk

    deployment.model.chat_stream = slow  # type: ignore[method-assign]
    triggers = (MissionTrigger("schedule", schedule="0 3 * * *"),)
    mission = await deployment.mission(
        scope="user", user_id=org.pat, deliveries=(), triggers=triggers
    )
    secrets = {which: new_secret(which)[0] for which in (SIGNING_SECRET, URL_SECRET)}
    async with org.db.session(tenant_org_id=org.id) as session:
        row = await session.get(MissionModel, mission.id)
        assert row is not None
        row.secrets = secrets
    shared = await deployment.mission(name="Shared", deliveries=())
    started = await start_run(deployment.app, mission, TriggerEvent("webhook", "go", trusted=True))
    await asyncio.wait_for(reached.wait(), 10)

    # Another of their sessions waits for a check, has a goal and holds a message; and they wrote
    # in a colleague's.
    waiting, colleagues = f"w_{org.id}", f"c_{org.id}"
    for session_id, owner in ((waiting, org.pat), (colleagues, org.admin)):
        await store.create_session(
            SessionRecord(session_id, org.id, owner, "Work", source=SessionSource.WEB_UI)
        )
    row_of = {"org_id": org.id, "session_id": waiting, "created_at": NOW}
    await org.add(
        SessionWaitModel(
            id=f"wait_{org.id}", kind="timer", target="", deadline=NOW + 9999, status="waiting",
            **row_of,
        ),
        SessionGoalModel(id=f"g_{org.id}", description="Go on", updated_at=NOW, **row_of),
        *(
            SessionQueuedMessageModel(
                id=f"q{n}_{org.id}", org_id=org.id, session_id=session_id, content="next",
                delivery="queue", author_user_id=org.pat,
            )
            for n, session_id in enumerate((waiting, colleagues))
        ),
    )  # fmt: skip

    async with deployment.client(org.owner, "owner") as boss:
        removed = await boss.delete(f"/v1/admin/users/{org.pat}")
    assert removed.status_code == 200, removed.text
    assert (removed.json()["paused_missions"], removed.json()["still_working"]) == (1, [])
    answering.set()
    await deployment.quiet()

    after = await state.mission_store.get(org.id, mission.id)
    assert (after.enabled, after.last_status) == (False, "paused: its owner was removed")
    known = await state.mission_store.secrets(org.id, mission.id)
    assert set(known) == set(secrets) and not set(known.values()) & set(secrets.values())
    assert (await state.mission_store.get(org.id, shared.id)).enabled
    assert await RunStore(org.db).open_of(org.id, mission.id) == []
    record = await store.get_session(started.session_id, org.id)
    assert not record.is_processing
    assert "assistant" not in {m.role for m in record.conversation_history}, "it was cut off"
    wait = await org.one(select(SessionWaitModel.status).where(SessionWaitModel.org_id == org.id))
    goal = await org.one(select(SessionGoalModel.status).where(SessionGoalModel.org_id == org.id))
    assert (wait, goal) == ("cancelled", "cancelled")
    for session_id in (waiting, colleagues):
        assert await QueuedMessageStore(org.db).pending(org.id, session_id) == []

    # Another replica, which had not heard, wakes one of their sessions.
    before = len(deployment.model.requests)
    await start_turn_on_session(
        deployment.app, org.id, waiting, "Check again", synthetic_prompt=True
    )
    await deployment.quiet()
    record = await store.get_session(waiting, org.id)
    assert "access to this organization was ended" in record.conversation_history[-1].content
    assert len(deployment.model.requests) == before, "nothing was asked for them"


async def test_who_was_removed_is_each_organizations_own(org: Org) -> None:
    other = Org(org.db)
    await other.add(OrganizationModel(id=other.id, name="Other", slug=other.id.replace("_", "-")))

    def row(of: Org) -> FormerMemberModel:
        return FormerMemberModel(
            org_id=of.id, user_id=org.pat, role="member", removed_by="x", removed_at=NOW
        )

    await org.add(row(org))
    await assert_isolated(org.db, FormerMemberModel, org.id, other.id)
    await assert_cannot_write_into(org.db, other.id, row(org))
