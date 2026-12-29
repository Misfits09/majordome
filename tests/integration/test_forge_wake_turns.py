"""The turn a pull request event starts, whole: the platform's own, never the person's words."""

from __future__ import annotations

import asyncio
import os
from collections.abc import AsyncIterator

import pytest
from api.db.models import OrganizationModel, UserModel
from api.db.session import DatabaseSessionManager
from api.services.github_events import deliver_repo_event
from api.services.github_watches import GithubWatchStore
from api.turns.tasks import start_turn_on_session

from specifications.interfaces.events import EventType, SessionEvent
from specifications.interfaces.git import RepoEvent
from specifications.interfaces.llm import (
    ChatMessage,
    ModelRequest,
    StreamChunk,
    is_automatic_opener,
)
from specifications.interfaces.session import SessionRecord
from tests.support.missions import MissionDeployment

TEST_DB_URL = os.getenv("TEST_DATABASE_URL", "")
ADMIN_DB_URL = os.getenv("ADMIN_DATABASE_URL", "")
needs_db = pytest.mark.skipif(
    not (TEST_DB_URL and ADMIN_DB_URL), reason="TEST/ADMIN_DATABASE_URL not configured"
)
REVIEW = RepoEvent(
    kind="review.submitted",
    repo_full_name="acme/api",
    summary="ada requested changes.\nPlease rename the helper.",
    pr_numbers=(7,),
    actor="ada",
    url="https://github.com/acme/api/pull/7#review",
    outcome="changes_requested",
    trusted=True,
)


@pytest.fixture(params=["memory", pytest.param("postgres", marks=needs_db)])
async def deployment(request: pytest.FixtureRequest) -> AsyncIterator[MissionDeployment]:
    if request.param == "memory":
        made, admin = MissionDeployment(), None
    else:
        made = MissionDeployment(DatabaseSessionManager(TEST_DB_URL))
        admin = DatabaseSessionManager(ADMIN_DB_URL)
        async with admin.session() as session:
            session.add(OrganizationModel(id=made.org, name=made.org, slug=made.org))
            await session.flush()
            session.add(
                UserModel(
                    id=f"boss_{made.org}",
                    org_id=made.org,
                    email=f"{made.org}@x.test",
                    name="Boss",
                    role="admin",
                )
            )
    yield made
    await made.quiet()
    if admin is not None:
        await made.state.db_manager.close()
        await admin.close()


async def test_a_wake_is_told_in_one_line_and_never_as_the_persons_message(
    deployment: MissionDeployment, monkeypatch: pytest.MonkeyPatch
) -> None:
    state, org = deployment.state, deployment.org
    session_id = f"s_{org}"
    asked = ChatMessage(role="user", content="Open the pull request", author_user_id=f"boss_{org}")
    await state.session_store.create_session(
        SessionRecord(
            session_id=session_id,
            tenant_org_id=org,
            tenant_user_id=f"boss_{org}",
            title="Rename",
            conversation_history=[asked, ChatMessage(role="assistant", content="Opened #7.")],
        )
    )
    await GithubWatchStore(state.db_manager).watch(org, session_id, "acme/api", pr_number=7)
    published: list[SessionEvent] = []
    publish = state.event_bus.publish

    async def record(event: SessionEvent) -> None:
        published.append(event)
        await publish(event)

    monkeypatch.setattr(state.event_bus, "publish", record)

    assert (await deliver_repo_event(deployment.app, org, REVIEW)).sessions == (session_id,)
    await deployment.quiet()

    stored = await state.session_store.get_session(session_id, org)
    assert stored is not None
    said = [(m.role, m.content) for m in stored.conversation_history[2:]]
    line = (
        "GitHub acme/api#7: ada requested changes. — the agent is picking it up "
        "https://github.com/acme/api/pull/7#review"
    )
    assert said[0] == ("system", line)
    assert [role for role, _ in said] == ["system", "assistant"], said
    (told,) = [e.payload for e in published if e.event_type == EventType.GITHUB_EVENT]
    assert told["line"] == line, "the open page and the reloaded one say the same"
    assert not [e for e in published if e.event_type == EventType.USER_MESSAGE]
    [opener] = [
        m
        for m in deployment.model.requests[-1].messages
        if m.role == "user" and "Please rename the helper." in (m.content or "")
    ]
    assert is_automatic_opener(opener), "the agent knows that nobody wrote it"


async def test_what_arrived_during_a_turn_is_told_the_same_way(
    deployment: MissionDeployment, monkeypatch: pytest.MonkeyPatch
) -> None:
    state, org = deployment.state, deployment.org
    session_id, owner = f"s_{org}", f"boss_{org}"
    await state.session_store.create_session(
        SessionRecord(
            session_id=session_id,
            tenant_org_id=org,
            tenant_user_id=owner,
            title="Rename",
            conversation_history=[],
        )
    )
    await GithubWatchStore(state.db_manager).watch(org, session_id, "acme/api", pr_number=7)
    working, go_on = asyncio.Event(), asyncio.Event()
    answer = deployment.model.chat_stream

    async def slowly(request: ModelRequest) -> AsyncIterator[StreamChunk]:
        if request.tools and not working.is_set():
            working.set()
            await go_on.wait()
        async for chunk in answer(request):
            yield chunk

    monkeypatch.setattr(deployment.model, "chat_stream", slowly)
    await start_turn_on_session(
        deployment.app, org, session_id, "Open the pull request", author_user_id=owner
    )
    await asyncio.wait_for(working.wait(), 10)
    await deliver_repo_event(deployment.app, org, REVIEW)
    go_on.set()
    await deployment.quiet()

    stored = await state.session_store.get_session(session_id, org)
    assert stored is not None
    said = [(m.role, str(m.content)) for m in stored.conversation_history]
    assert [role for role, _ in said] == ["user", "assistant", "system", "assistant"], said
    assert said[2][1].startswith("GitHub acme/api#7: ada requested changes. https://")
    told = [m.content or "" for m in deployment.model.requests[-1].messages]
    assert any("Please rename the helper." in text for text in told)
