"""A session that waits is woken once, by whatever ends the wait first, with its requester's rights.

Real PostgreSQL, turn engine and wait store; only the model is scripted.
"""

from __future__ import annotations

import asyncio
import os
import time
import uuid
from collections.abc import AsyncIterator
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from agent_core.orchestrator import AsyncReActOrchestrator
from agent_core.tools.registry import ToolRegistry
from api.bootstrap.background import wake_due_waits
from api.db.session import DatabaseSessionManager, current_tenant_org_id
from api.db.store import PostgresSessionStore
from api.events import AsyncIOEventBus
from api.services.github_events import deliver_repo_event
from api.services.github_watches import GithubWatchStore
from api.services.metrics import GlobalConcurrencyGate, SessionWriteLocks
from api.services.waits import PostgresWaitStore, SessionWait, settle_waits
from api.turns import waits
from api.turns.shared import _background_tasks
from api.turns.tasks import run_guarded_turn
from api.turns.waits import _Target, adopt_unwatched_waits
from sandbox_driver.fake_driver import FakeSandboxDriver

from specifications.interfaces.git import RepoEvent
from specifications.interfaces.session import SessionRecord
from tests.turn_harness import ScriptedModel

TEST_DB_URL = os.getenv("TEST_DATABASE_URL", "")
ADMIN_DB_URL = os.getenv("ADMIN_DATABASE_URL", "")

pytestmark = pytest.mark.skipif(
    not (TEST_DB_URL and ADMIN_DB_URL), reason="TEST/ADMIN_DATABASE_URL not configured"
)


class _Platform:
    """One replica: the state the API keeps, on a real database."""

    def __init__(self, db: DatabaseSessionManager, admin: DatabaseSessionManager) -> None:
        suffix = uuid.uuid4().hex[:8]
        self.org, self.session_id, self.admin = f"org_w_{suffix}", f"sess_w_{suffix}", admin
        self.model = ScriptedModel()
        driver = FakeSandboxDriver()
        registry = ToolRegistry(driver=driver, session_id=self.session_id)
        self.state = SimpleNamespace(
            session_store=PostgresSessionStore(db),
            wait_store=PostgresWaitStore(db),
            event_bus=AsyncIOEventBus(),
            orchestrator=AsyncReActOrchestrator(gateway=self.model, registry=registry),
            sandbox_driver=driver,
            tool_registry=registry,
            db_manager=db,
            global_concurrency_gate=GlobalConcurrencyGate(4),
            session_write_locks=SessionWriteLocks(16),
        )
        self.app: Any = SimpleNamespace(state=self.state)

    async def open(self, owner: str = "user_w") -> None:
        await self.state.session_store.create_session(
            SessionRecord(
                session_id=self.session_id,
                tenant_org_id=self.org,
                tenant_user_id=owner,
                title="Waits",
            )
        )

    async def ask(self, prompt: str, *steps: Any, author: str = "user_w") -> None:
        self.model.steps.extend(steps)
        token = current_tenant_org_id.set(self.org)
        try:
            await run_guarded_turn(
                session_id=self.session_id,
                prompt=prompt,
                orchestrator=self.state.orchestrator,
                event_bus=self.state.event_bus,
                driver=self.state.sandbox_driver,
                registry=self.state.tool_registry,
                store=self.state.session_store,
                db_mgr=self.state.db_manager,
                author_user_id=author,
                concurrency_gate=self.state.global_concurrency_gate,
                session_locks=self.state.session_write_locks,
            )
        finally:
            current_tenant_org_id.reset(token)

    async def due_wait(self, kind: str = "time", target: str = "5") -> None:
        past, wait_id = int(time.time()) - 60, f"wait_{uuid.uuid4().hex[:8]}"
        await self.state.wait_store.create_wait(
            SessionWait(wait_id, self.session_id, self.org, kind, target, past)
        )

    async def settle(self) -> None:
        """Run the sweeper once, as its loop does, then let every turn it started end."""
        await wake_due_waits(self.app, self.admin)
        await adopt_unwatched_waits(self.app, self.admin)
        for _ in range(100):
            mine = [t for t in _background_tasks if not t.done()]
            if not mine:
                return
            await asyncio.wait(mine, timeout=0.1)

    async def answers(self) -> list[str]:
        record = await self.state.session_store.get_session(self.session_id, self.org)
        return [m.content for m in record.conversation_history if m.role == "assistant"]


@pytest.fixture
async def platform() -> AsyncIterator[_Platform]:
    db, admin = DatabaseSessionManager(TEST_DB_URL), DatabaseSessionManager(ADMIN_DB_URL)
    running = _Platform(db, admin)
    await running.open()
    yield running
    await db.close()
    await admin.close()


async def test_a_wait_left_by_a_stopped_server_wakes_its_session(platform: _Platform) -> None:
    await platform.due_wait()
    platform.model.final_text = "Back to work."

    await platform.settle()

    assert await platform.answers() == ["Back to work."]


async def test_two_waits_due_together_wake_the_session_once(platform: _Platform) -> None:
    await platform.due_wait()
    await platform.due_wait(kind="ci_status", target="acme/lib#1111")
    platform.model.final_text = "Once for both."

    await platform.settle()

    assert await platform.answers() == ["Once for both."]
    asked = " ".join(m.content or "" for m in platform.model.requests[0].messages)
    assert "No ci_status result arrived for acme/lib#1111" in asked, "what to check, not 'expired'"


async def test_the_woken_turn_waits_for_the_turn_already_running(platform: _Platform) -> None:
    """One writer per session: the wake must not run beside a turn a person started."""
    await platform.due_wait()
    platform.model.final_text = "After yours."

    async with platform.state.session_write_locks.lock(platform.session_id):
        await wake_due_waits(platform.app, platform.admin)
        await asyncio.sleep(0.3)
        assert await platform.answers() == []
    await platform.settle()

    assert await platform.answers() == ["After yours."]


async def test_a_wait_that_ended_is_not_woken_again_at_its_deadline(
    platform: _Platform, monkeypatch: pytest.MonkeyPatch
) -> None:
    platform.model.final_text = "Checked once."
    await platform.ask(
        "Check again in a second.", ("call", "wait_for", {"target": "time", "identifier": "1"})
    )
    await asyncio.sleep(1.5)
    # Long after its deadline, as the sweeper sees it.
    monkeypatch.setattr("api.bootstrap.background.SWEEP_GRACE_SECONDS", -60)
    await platform.settle()

    answers = await platform.answers()
    assert [a for a in answers if a] == ["Checked once."], answers


async def test_a_cancelled_wait_wakes_nobody(platform: _Platform) -> None:
    await platform.ask(
        "Check again in a second.", ("call", "wait_for", {"target": "time", "identifier": "1"})
    )
    before = await platform.answers()
    await settle_waits(
        platform.state.wait_store, platform.session_id, platform.org, status="cancelled"
    )
    await asyncio.sleep(1.5)
    await platform.settle()

    assert await platform.answers() == before


async def test_the_turn_after_a_wait_is_still_its_requesters(platform: _Platform) -> None:
    """A colleague's request stays theirs (spend, subscription), not the session owner's."""
    await platform.ask(
        "Check again in a second.",
        ("call", "wait_for", {"target": "time", "identifier": "1"}),
        author="colleague",
    )
    await asyncio.sleep(1.5)
    await platform.settle()

    requesters = [s.requester_user_id for s in platform.model.scopes if s is not None]
    assert len(requesters) >= 2 and set(requesters) == {"colleague"}


async def test_the_ci_result_a_webhook_brings_ends_the_wait_and_the_session_keeps_following(
    platform: _Platform, monkeypatch: pytest.MonkeyPatch
) -> None:
    watches = GithubWatchStore(platform.state.db_manager)
    await watches.watch(platform.org, platform.session_id, "acme/api", pr_number=7)
    await platform.due_wait(kind="ci_status", target="acme/api#7")
    platform.model.final_text = "Fixed the build."

    await deliver_repo_event(
        platform.app,
        platform.org,
        RepoEvent(
            kind="check_run.completed",
            repo_full_name="acme/api",
            pr_numbers=(7,),
            branch="fix",
            actor="ci",
            summary="build failed",
            outcome="failure",
            trusted=True,
        ),
    )
    await platform.settle()

    assert await platform.answers() == ["Fixed the build."], "woken by the event, not again later"
    [watch] = await watches.for_session(platform.org, platform.session_id)
    assert watch.active, "a reviewer's comment must still reach it"


async def test_a_wait_that_times_out_does_not_stop_following_the_pull_request(
    platform: _Platform, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("api.turns.waits._target_of", _one_second)
    monkeypatch.setattr("api.turns.waits._ci_already_settled", AsyncMock(return_value=None))
    platform.model.final_text = "Nothing yet."

    await platform.ask(
        "Wait for CI.",
        ("call", "wait_for", {"target": "ci_status", "identifier": "acme/api#7"}),
    )
    await asyncio.sleep(1.5)
    await platform.settle()

    assert [a for a in await platform.answers() if a] == ["Nothing yet."]
    watches = await GithubWatchStore(platform.state.db_manager).for_session(
        platform.org, platform.session_id
    )
    assert [(w.repo, w.pr_number, w.active) for w in watches] == [("acme/api", 7, True)]


def _one_second(*_args: Any) -> _Target:
    return _Target("ci_status", "acme/api#7", 1, repo="acme/api", number=7)


async def test_a_wait_whose_watcher_died_is_watched_again_and_wakes_its_session(
    platform: _Platform, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A restart or a dead pod takes the poll with it; the awaited process still finishes."""
    monkeypatch.setattr(waits, "PROCESS_POLL_SECONDS", 0.05)
    await platform.state.wait_store.create_wait(
        SessionWait(
            f"wait_{uuid.uuid4().hex[:8]}",
            platform.session_id,
            platform.org,
            "process_exit",
            "p0a1b2c",
            int(time.time()) + 3600,
            metadata={"requester": "user_w"},
            watched_until=int(time.time()) - 1,
        )
    )
    platform.model.final_text = "The build is done."

    async def finished(*_: Any) -> Any:
        return SimpleNamespace(running=False)

    monkeypatch.setattr("agent_core.tools.processes.get_process", finished)

    await platform.settle()

    assert await platform.answers() == ["The build is done."]


async def test_a_wait_still_watched_is_left_to_its_watcher(platform: _Platform) -> None:
    await platform.state.wait_store.create_wait(
        SessionWait(
            f"wait_{uuid.uuid4().hex[:8]}",
            platform.session_id,
            platform.org,
            "process_exit",
            "p0a1b2c",
            int(time.time()) + 3600,
            watched_until=int(time.time()) + 25,
        )
    )

    await platform.settle()

    assert not platform.model.requests
