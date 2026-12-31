"""Watches on PostgreSQL: they persist, and an organization never sees another's."""

from __future__ import annotations

import asyncio
import os
import uuid
from dataclasses import replace
from typing import Any

import pytest
from api.db.session import current_tenant_org_id
from api.main import app
from api.services import github_events
from api.services.accepted_turns import AcceptedTurnStore
from api.services.ci_state import CiVerdict
from api.services.github_events import Delivered, deliver_repo_event
from api.services.github_watches import (
    MAX_WAKES_PER_WATCH,
    GithubWatchStore,
    pushed_head,
    record_publication,
)
from api.services.queued_messages import TurnChoices
from api.services.waits import SessionWait
from api.turns import tasks as turn_tasks
from fastapi.testclient import TestClient

from specifications.interfaces.git import RepoEvent

pytestmark = pytest.mark.skipif(not os.getenv("TEST_DATABASE_URL"), reason="needs PostgreSQL")

HEADERS = {
    "X-Tenant-Org-Id": "test_org",
    "X-Tenant-User-Id": "watch_db_user",
    "X-User-Role": "admin",
}


def test_a_watch_survives_a_round_trip_and_is_invisible_to_another_organization() -> None:
    repo = f"acme/watch-{uuid.uuid4().hex[:6]}"
    with TestClient(app) as client:
        session_id = client.post(
            "/v1/sessions", json={"title": "follows a pr"}, headers=HEADERS
        ).json()["session_id"]
        manager = app.state.db_manager

        async def scenario() -> tuple[list[str], list[str], list[dict[str, object]], list[str]]:
            current_tenant_org_id.set("test_org")
            store = GithubWatchStore(manager)
            watch = await store.watch("test_org", session_id, repo, pr_number=7, user_id="u")
            await store.record_delivery(
                watch, {"summary": "CI failed", "at": 1}, woke=False, finished=False
            )
            mine = [w.id for w in await store.matching("test_org", repo, (7,), None)]
            theirs = [w.id for w in await store.matching("usage_org", repo, (7,), None)]
            pending = await store.take_pending("test_org", session_id)
            await store.unwatch("test_org", session_id, repo)
            after = [w.id for w in await store.matching("test_org", repo, (7,), None)]
            return mine, theirs, pending, after

        mine, theirs, pending, after = client.portal.call(scenario)
        client.delete(f"/v1/sessions/{session_id}", headers=HEADERS)

    assert len(mine) == 1 and theirs == []
    assert [e["summary"] for e in pending] == ["CI failed"]
    assert after == []


def test_events_arriving_together_lose_none_of_each_other() -> None:
    """A review with several comments arrives as a burst: each write replaced the whole row, so
    of ten events one was kept, and the wake limit did not hold."""
    repo = f"acme/burst-{uuid.uuid4().hex[:6]}"
    with TestClient(app) as client:
        session_id = client.post("/v1/sessions", json={"title": "burst"}, headers=HEADERS).json()[
            "session_id"
        ]
        manager = app.state.db_manager

        async def scenario() -> tuple[list[object], list[object], list[object], int]:
            current_tenant_org_id.set("test_org")
            store = GithubWatchStore(manager)
            watch = await store.watch("test_org", session_id, repo, pr_number=7, user_id="u")
            await asyncio.gather(
                *(
                    store.record_delivery(
                        watch, {"summary": str(n), "at": n}, woke=False, finished=False
                    )
                    for n in range(20)
                )
            )
            claims = await asyncio.gather(*(store.claim_wake(watch) for _ in range(20)))
            told = await asyncio.gather(
                *(store.claim_ci(watch, "a" * 40, failed=True) for _ in range(20))
            )
            pending = await store.take_pending("test_org", session_id)
            await store.pushed("test_org", session_id, repo)
            (after,) = await store.for_session("test_org", session_id)
            return pending, list(claims), list(told), after.wakes_used

        pending, claims, told, after_push = client.portal.call(scenario)
        client.delete(f"/v1/sessions/{session_id}", headers=HEADERS)

    assert [event["at"] for event in pending] == list(range(20))
    assert sorted(c for c in claims if c) == list(range(1, MAX_WAKES_PER_WATCH + 1))
    assert told.count(True) == 1
    assert after_push == 0


def test_an_event_delivered_on_another_replica_during_a_turn_is_kept_for_it() -> None:
    """The busy check only knew this process, so a replica started a second turn that waited for
    the first one's lock, and the agent's own comment could wake it."""
    repo = f"acme/replica-{uuid.uuid4().hex[:6]}"
    with TestClient(app) as client:
        session_id = client.post(
            "/v1/sessions", json={"title": "busy elsewhere"}, headers=HEADERS
        ).json()["session_id"]
        manager = app.state.db_manager

        async def scenario() -> tuple[Delivered, list[dict[str, object]]]:
            current_tenant_org_id.set("test_org")
            store = GithubWatchStore(manager)
            await store.watch("test_org", session_id, repo, pr_number=7, user_id="u")
            # The turn of another replica: it is in the database, not in this process.
            accepted = AcceptedTurnStore(manager)
            await accepted.accept(
                "test_org",
                session_id,
                "work",
                message_id=f"msg_{uuid.uuid4().hex}",
                author_user_id=None,
                limits=None,
                choices=TurnChoices(),
            )
            event = RepoEvent(
                kind="review.submitted",
                repo_full_name=repo,
                summary="bob reviewed",
                pr_numbers=(7,),
                actor="bob",
                trusted=True,
                mentions_agent=True,
            )
            delivered = await deliver_repo_event(app, "test_org", event)
            current_tenant_org_id.set("test_org")
            return delivered, await store.take_pending("test_org", session_id)

        delivered, pending = client.portal.call(scenario)
        client.delete(f"/v1/sessions/{session_id}", headers=HEADERS)

    assert delivered.taken_by == (session_id,)
    assert [event.get("missed") for event in pending] == [True]


def test_results_arriving_together_end_the_ci_wait_with_one_turn_on_postgresql(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = f"acme/waits-{uuid.uuid4().hex[:6]}"
    spawned: list[tuple[str, str]] = []

    def spawn(**request: Any) -> object:
        spawned.append((request["session_id"], request["prompt"]))
        return object()

    async def read_ci(*_args: Any) -> CiVerdict:
        return CiVerdict("failed", ("tests",), 1)

    monkeypatch.setattr(turn_tasks, "_spawn_background_turn", spawn)
    monkeypatch.setattr(github_events, "read_commit_ci", read_ci)
    failed = RepoEvent(
        kind="check_suite.completed",
        repo_full_name=repo,
        summary="CI failed",
        pr_numbers=(7,),
        branch="agent/fix",
        outcome="failure",
        trusted=True,
        head_sha="c" * 40,
    )
    with TestClient(app) as client:
        session_id = client.post("/v1/sessions", json={"title": "waits"}, headers=HEADERS).json()[
            "session_id"
        ]

        async def scenario() -> tuple[list[str], str, str]:
            current_tenant_org_id.set("test_org")
            waits, sessions = app.state.wait_store, app.state.session_store
            await GithubWatchStore(app.state.db_manager).watch(
                "test_org", session_id, repo, pr_number=7, user_id="watch_db_user"
            )
            await waits.create_wait(
                SessionWait(
                    id=f"wait_{uuid.uuid4().hex[:8]}",
                    session_id=session_id,
                    tenant_org_id="test_org",
                    kind="ci_status",
                    target=f"{repo}#7",
                    deadline=2**31,
                )
            )
            await record_publication(
                app.state.db_manager, sessions, "test_org", session_id, repo, "agent/fix", "a" * 40
            )
            await deliver_repo_event(
                app,
                "test_org",
                replace(
                    failed,
                    kind="pull_request.synchronized",
                    before_sha="a" * 40,
                    head_sha="c" * 40,
                ),
            )
            current_tenant_org_id.set("test_org")
            record = await sessions.get_session(session_id)
            head = pushed_head(record.metadata, repo, "agent/fix")
            await asyncio.gather(*(deliver_repo_event(app, "test_org", failed) for _ in range(3)))
            current_tenant_org_id.set("test_org")
            active = await waits.list_active_waits(session_id, "test_org")
            # Starting the app also resumes turns other tests left unfinished.
            ours = [prompt for owner, prompt in spawned if owner == session_id]
            return ours, head, ",".join(w.status for w in active)

        turns, head, active = client.portal.call(scenario)
        client.delete(f"/v1/sessions/{session_id}", headers=HEADERS)

    assert head == "c" * 40
    assert len(turns) == 1 and active == ""
