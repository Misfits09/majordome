"""The sidebar's views of the sessions a person can see: their own, their teams', and the rest
shared with them, with the same answer from the in-memory and the PostgreSQL store."""

from __future__ import annotations

import time
from collections.abc import AsyncIterator
from typing import Any

import pytest
from api.db.models import UserModel
from api.db.session import DatabaseSessionManager
from api.store import InMemorySessionStore

from specifications.interfaces.session import (
    SessionListView,
    SessionRecord,
    SessionStoreProtocol,
)
from tests.support.rls import TEST_DATABASE_URL, add_row, two_orgs

TEAM = "team_platform"
MEMBER_OF = "team_sales"
# Each session, its owner, its metadata, and the view the viewer ("me") sees it in.
SESSIONS: dict[str, tuple[str, dict[str, Any], SessionListView | None]] = {
    "mine": ("me", {}, "personal"),
    "my_personal_mission_run": ("me", {"mission_id": "m1", "shared_teams": []}, "personal"),
    "mine_shared_with_everyone": ("me", {"is_shared": True}, "personal"),
    "my_team_mission_run": ("me", {"mission_id": "m2", "shared_teams": [TEAM]}, "team"),
    "bobs_for_the_team": ("bob", {"shared_teams": [TEAM]}, "team"),
    "bobs_shared_with_everyone": ("bob", {"is_shared": True}, "shared"),
    "bobs_with_me_as_collaborator": ("bob", {"collaborators": ["me"]}, "shared"),
    "my_organization_mission_run": ("me", {"mission_id": "m3", "is_shared": True}, "shared"),
    "bobs_private": ("bob", {}, None),
    "run_i_called": (
        "bob",
        {"mission_id": "m6", "restricted": {"readers": ["me"], "running": True}},
        "shared",
    ),
    "run_someone_called": ("bob", {"restricted": {"readers": ["eve"], "running": True}}, None),
    # A team's mission whose session is shared with nobody: its administrators see it.
    "run_of_a_team_i_administer": ("bob", {"mission_id": "m4", "mission_team": TEAM}, "team"),
    "run_of_a_team_i_am_in": ("bob", {"mission_id": "m5", "mission_team": MEMBER_OF}, None),
}


async def _memory_store() -> AsyncIterator[tuple[SessionStoreProtocol, str, dict[str, str]]]:
    yield InMemorySessionStore(), "org_views", {"me": "me", "bob": "bob"}


async def _postgres_store() -> AsyncIterator[tuple[SessionStoreProtocol, str, dict[str, str]]]:
    from api.db.store import PostgresSessionStore

    db = DatabaseSessionManager(TEST_DATABASE_URL)
    try:
        org, _ = await two_orgs(db)
        bob = f"bob_{org}"
        now = int(time.time())
        await add_row(
            db, org, UserModel(id=bob, org_id=org, email=f"{bob}@t.com", name="Bob", created_at=now)
        )
        yield PostgresSessionStore(db), org, {"me": f"u_{org}", "bob": bob}
    finally:
        await db.close()


@pytest.fixture(params=["memory", "postgres"])
async def store(
    request: pytest.FixtureRequest,
) -> AsyncIterator[tuple[SessionStoreProtocol, str, dict[str, str]]]:
    if request.param == "postgres" and not TEST_DATABASE_URL:
        pytest.skip("Requires disposable test PostgreSQL with RLS")
    factory = _postgres_store if request.param == "postgres" else _memory_store
    async for value in factory():
        yield value


def _metadata(raw: dict[str, Any], users: dict[str, str]) -> dict[str, Any]:
    collaborators = [users[name] for name in raw.get("collaborators", [])]
    changed = {**raw, **({"collaborators": collaborators} if collaborators else {})}
    if restricted := raw.get("restricted"):
        readers = [users.get(name, name) for name in restricted["readers"]]
        changed["restricted"] = {**restricted, "readers": readers}
    return changed


@pytest.mark.asyncio
async def test_each_view_lists_exactly_its_sessions(
    store: tuple[SessionStoreProtocol, str, dict[str, str]],
) -> None:
    sessions, org, users = store
    for title, (owner, raw, _) in SESSIONS.items():
        await sessions.create_session(
            SessionRecord(
                session_id=f"s_{title}_{org}"[:60],
                tenant_org_id=org,
                tenant_user_id=users[owner],
                title=title,
                metadata=_metadata(raw, users),
            )
        )

    async def listed(view: SessionListView) -> set[str]:
        page = await sessions.list_sessions_page(
            org,
            visible_to_user_id=users["me"],
            visible_to_teams=(TEAM, MEMBER_OF),
            administered_teams=(TEAM,),
            view=view,
            limit=50,
        )
        return {record.title for record in page.records}

    for view in ("personal", "team", "shared"):
        expected = {title for title, (_, _, seen) in SESSIONS.items() if seen == view}
        assert await listed(view) == expected, view
    assert await listed("all") == {t for t, (_, _, seen) in SESSIONS.items() if seen is not None}
