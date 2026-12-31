"""The budgets of a long task belong to that task, and the person can see and stop them.

Runs against the in-memory stores, and against PostgreSQL when ``TEST_DATABASE_URL`` is set.
"""

from __future__ import annotations

import asyncio
import os
import time
import uuid
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from agent_core.turn_stop import TurnStops
from api.db.session import DatabaseSessionManager
from api.db.store import PostgresSessionStore
from api.main import app
from api.services.goals import cancel_goal, pause_goal
from api.services.settings import save_org_config
from api.services.waits import SessionWait
from api.store import InMemorySessionStore
from api.turns.context import TurnRequest
from api.turns.continuation import check_and_schedule_continuation, get_goal_store, start_task
from api.turns.outcome import Outcome
from fastapi.testclient import TestClient

from specifications.interfaces.events import EventType
from specifications.interfaces.session import GoalStatus, SessionGoal, SessionRecord
from tests.turn_harness import ScriptedModel, TurnOutcome, run_turn
from tests.unit.test_steering import _steer_during_request

ORG = "test_org"


class Task:
    """One session's long work, driven turn by turn through the real continuation check."""

    def __init__(self, db: DatabaseSessionManager | None) -> None:
        self.db = db
        self.session_id = f"goal_{uuid.uuid4().hex[:10]}"
        self.bus = MagicMock()
        self.bus.publish = AsyncMock()
        self.session = SessionRecord(
            session_id=self.session_id,
            tenant_org_id=ORG,
            tenant_user_id="member_user",
            title="Long task",
        )
        self.req = TurnRequest(
            self.session_id,
            "Go on",
            SimpleNamespace(stops=TurnStops()),  # type: ignore[arg-type]
            self.bus,
            None,
            None,
            InMemorySessionStore(),
            db_mgr=db,
        )

    async def turn_ends(self, outcome: Outcome, *, work_left: bool) -> bool:
        """Whether a turn ending this way is followed by another one."""
        self.session.metadata = {"plan_md": "- [ ] a step" if work_left else "- [x] a step"}
        ctx: Any = SimpleNamespace(
            session_id=self.session_id,
            session=self.session,
            effective_model="m",
            req=self.req,
            state=SimpleNamespace(
                outcome=outcome,
                is_continuation=False,
                trace=SimpleNamespace(prompt_tokens=10, completion_tokens=5, cost_usd=0.01),
            ),
        )
        with patch("api.turns.tasks._spawn_background_turn"):
            return await check_and_schedule_continuation(ctx)

    async def asked(self) -> None:
        await start_task(self.req, ORG)

    async def goal(self) -> SessionGoal | None:
        return await get_goal_store(self.db).get_goal(self.session_id, ORG)

    def published(self) -> list[dict[str, Any]]:
        return [
            call.args[0].payload
            for call in self.bus.publish.await_args_list
            if call.args[0].event_type is EventType.GOAL_UPDATED
        ]


@pytest.fixture(params=["memory", "postgres"])
async def task(request: pytest.FixtureRequest, tenant_rows: None) -> Any:
    await save_org_config(None, ORG, "budgets", {"max_continuations": 3}, [])
    if request.param == "memory":
        yield Task(None)
        return
    url = os.getenv("TEST_DATABASE_URL")
    if not url:
        pytest.skip("needs PostgreSQL")
    db = DatabaseSessionManager(url)
    await save_org_config(db, ORG, "budgets", {"max_continuations": 3}, [])
    task = Task(db)
    await PostgresSessionStore(db).create_session(task.session)
    yield task
    await db.close()


async def _age(task: Task, hours: int) -> None:
    """As if the goal had been made ``hours`` ago, its continuations used."""
    store = get_goal_store(task.db)
    goal = await store.get_goal(task.session_id, ORG)
    assert goal is not None
    goal.created_at = int(time.time()) - hours * 3600
    goal.continuation_count = goal.max_continuations
    await store.create_goal(goal)


async def test_each_long_task_continues_on_budgets_of_its_own(task: Task) -> None:
    assert await task.turn_ends(Outcome.STEP_LIMIT, work_left=True)
    first = await task.goal()
    assert first is not None and first.status == GoalStatus.ACTIVE
    # The continuation finishes the work without reaching the step limit: the task is over.
    assert not await task.turn_ends(Outcome.COMPLETED, work_left=False)
    closed = await task.goal()
    assert closed is not None and closed.status == GoalStatus.COMPLETED
    assert task.published()[-1]["status"] == "completed"

    assert await task.turn_ends(Outcome.STEP_LIMIT, work_left=True)
    second = await task.goal()
    assert second is not None and second.id != first.id
    assert (second.continuation_count, second.status) == (1, GoalStatus.ACTIVE)
    assert task.published()[-1]["status"] == "active"


async def test_a_new_request_is_not_charged_for_the_task_before_it(task: Task) -> None:
    assert await task.turn_ends(Outcome.STEP_LIMIT, work_left=True)
    # The continuation ends to ask something, with work left: the task stays open.
    assert not await task.turn_ends(Outcome.COMPLETED, work_left=True)
    await _age(task, hours=5)

    await task.asked()

    assert await task.turn_ends(Outcome.STEP_LIMIT, work_left=True)
    goal = await task.goal()
    assert goal is not None and goal.continuation_count == 1
    assert goal.created_at > time.time() - 60


async def test_a_stopped_long_task_stays_stopped_until_someone_asks_again(task: Task) -> None:
    assert await task.turn_ends(Outcome.STEP_LIMIT, work_left=True)
    store = get_goal_store(task.db)
    goal = await task.goal()
    assert goal is not None
    await cancel_goal(store, task.bus, task.session_id, ORG)

    assert not await task.turn_ends(Outcome.STEP_LIMIT, work_left=True)
    await task.asked()
    assert await task.turn_ends(Outcome.STEP_LIMIT, work_left=True)


async def test_the_person_is_told_when_a_budget_is_nearly_used(task: Task) -> None:
    await save_org_config(task.db, ORG, "budgets", {"goal_max_total_tokens": 18}, [])

    assert await task.turn_ends(Outcome.STEP_LIMIT, work_left=True)

    said = task.published()[-1]
    assert said["warning"] == "Token budget at 83%: 15 of 18 tokens"
    assert said["max_total_tokens"] == 18 and said["started_at"] > 0


async def test_a_task_the_platform_wakes_again_keeps_its_budgets(task: Task) -> None:
    assert await task.turn_ends(Outcome.STEP_LIMIT, work_left=True)
    first = await task.goal()
    assert first is not None
    await pause_goal(get_goal_store(task.db), task.bus, task.session_id, ORG)

    assert await task.turn_ends(Outcome.STEP_LIMIT, work_left=True)

    goal = await task.goal()
    assert goal is not None and goal.id == first.id
    assert (goal.status, goal.continuation_count) == (GoalStatus.ACTIVE, 2)


_UNFINISHED = (
    "update_task_checklist",
    {"tasks": [{"id": "1", "title": "Migrate the callers", "status": "pending"}]},
)


class _Unreachable(ScriptedModel):
    async def chat_stream(self, request: Any) -> Any:
        raise RuntimeError("the provider is unreachable")
        yield  # pragma: no cover - makes this a stream


async def _running_task(org: str, status: GoalStatus = GoalStatus.ACTIVE) -> None:
    """A long task already under way in the session ``run_turn`` is about to run."""
    await get_goal_store(None).create_goal(
        SessionGoal(
            id=f"goal_{org}",
            session_id=f"session_{org}",
            tenant_org_id=org,
            description="Long",
            status=status,
        )
    )


async def _status_after(org: str, outcome: TurnOutcome) -> tuple[GoalStatus, list[str]]:
    goal = await get_goal_store(None).get_goal(f"session_{org}", org)
    assert goal is not None
    told = [
        event.payload["status"]
        for event in outcome.events
        if getattr(event, "event_type", None) == EventType.GOAL_UPDATED
    ]
    return goal.status, told


async def test_a_new_message_gives_the_next_long_task_budgets_of_its_own(
    tenant_rows: None,
) -> None:
    org = f"goals_{uuid.uuid4().hex[:8]}"
    await _running_task(org, GoalStatus.CANCELLED)

    # Work is left at the end: a turn with nothing to do would close the goal by itself.
    outcome = await run_turn(org, prompt="Now do the other thing", script=[_UNFINISHED])

    assert await _status_after(org, outcome) == (GoalStatus.COMPLETED, ["completed"])


async def test_a_request_taken_mid_turn_does_so_too(
    monkeypatch: pytest.MonkeyPatch, tenant_rows: None
) -> None:
    org = f"goals_{uuid.uuid4().hex[:8]}"
    await _running_task(org, GoalStatus.CANCELLED)
    _steer_during_request(monkeypatch, 2, f"session_{org}")

    # Started by the platform, so only the message sent meanwhile can reset the budgets.
    steps = [_UNFINISHED, ("list_dir", {"path": "a"}), ("list_dir", {"path": "b"})]
    outcome = await run_turn(org, synthetic_prompt=True, script=steps)

    taken = [m.name for m in outcome.session.conversation_history if m.role == "user"]
    assert taken == ["user_steering"], "the running turn took it"
    assert (await _status_after(org, outcome))[0] == GoalStatus.COMPLETED


@pytest.mark.parametrize("failing", [False, True], ids=["ends with work left", "fails"])
async def test_a_turn_nothing_follows_leaves_no_long_task_running(
    failing: bool, tenant_rows: None
) -> None:
    org = f"goals_{uuid.uuid4().hex[:8]}"
    await _running_task(org)

    outcome = await run_turn(
        org,
        synthetic_prompt=True,
        script=[_UNFINISHED],
        model=_Unreachable() if failing else None,
    )

    assert await _status_after(org, outcome) == (GoalStatus.PAUSED, ["paused"])


async def test_a_turn_that_waits_keeps_its_long_task_running(tenant_rows: None) -> None:
    org = f"goals_{uuid.uuid4().hex[:8]}"
    await _running_task(org)

    outcome = await run_turn(
        org,
        synthetic_prompt=True,
        script=[("wait_for", {"target": "time", "identifier": "600"})],
    )

    assert outcome.session.metadata["last_turn_status"] == "waiting"
    assert await _status_after(org, outcome) == (GoalStatus.ACTIVE, [])


@pytest.mark.parametrize("by", ["stop", "cancelling the wait"])
def test_an_idle_session_that_nothing_will_wake_shows_no_long_task(by: str) -> None:
    with TestClient(app) as client:
        session_id = client.post("/v1/sessions", json={"title": "Waits"}).json()["session_id"]

        async def seed() -> None:
            await app.state.goal_store.create_goal(
                SessionGoal(
                    id=f"goal_{session_id}",
                    session_id=session_id,
                    tenant_org_id="default_org",
                    description="Waits",
                )
            )
            await app.state.wait_store.create_wait(
                SessionWait(
                    id=f"wait_{session_id}",
                    session_id=session_id,
                    tenant_org_id="default_org",
                    kind="time",
                    target="600",
                    deadline=int(time.time()) + 600,
                )
            )

        assert client.portal is not None
        client.portal.call(seed)

        if by == "stop":
            done = client.delete(f"/v1/sessions/{session_id}/turns")
        else:
            done = client.post(f"/v1/sessions/{session_id}/waits/wait_{session_id}/cancel")

        assert done.status_code == 200, done.text
        assert client.get(f"/v1/sessions/{session_id}/goals").json()["status"] == "paused"


def test_a_tab_that_connects_is_given_the_long_task_that_is_running() -> None:
    with TestClient(app) as client:
        session_id = client.post("/v1/sessions", json={"title": "Long"}).json()["session_id"]
        goal = SessionGoal(
            id="goal_sync",
            session_id=session_id,
            tenant_org_id="default_org",
            description="Long",
            continuation_count=2,
        )

        async def seed() -> None:
            await app.state.goal_store.create_goal(goal)

        assert client.portal is not None
        client.portal.call(seed)

        with client.websocket_connect(f"/v1/sessions/{session_id}/ws?token=dev_token") as ws:
            assert ws.receive_json()["goal"]["continuation_count"] == 2

        assert client.post(f"/v1/sessions/{session_id}/goals/cancel").json() == {
            "status": "cancelled",
            "session_id": session_id,
        }
        with client.websocket_connect(f"/v1/sessions/{session_id}/ws?token=dev_token") as ws:
            assert ws.receive_json()["goal"] is None


async def _racing(task: Task, monkeypatch: pytest.MonkeyPatch, method: str) -> None:
    """Someone cancels the long task right after ``method`` of the ending turn's store returns:
    from another connection, as another replica would."""
    store = get_goal_store(task.db)
    before = getattr(type(store), method)
    done = False

    async def then_cancelled(self: Any, *args: Any, **kwargs: Any) -> Any:
        nonlocal done
        result = await before(self, *args, **kwargs)
        if not done:
            done = True
            await cancel_goal(store, task.bus, task.session_id, ORG)
        return result

    monkeypatch.setattr(type(store), method, then_cancelled)


@pytest.mark.parametrize("status", [GoalStatus.ACTIVE, GoalStatus.PAUSED])
@pytest.mark.parametrize("after", ["get_goal", "record_consumption"])
async def test_a_long_task_cancelled_as_its_turn_ends_stays_cancelled(
    task: Task, monkeypatch: pytest.MonkeyPatch, after: str, status: GoalStatus
) -> None:
    assert await task.turn_ends(Outcome.STEP_LIMIT, work_left=True)
    if status is GoalStatus.PAUSED:
        await pause_goal(get_goal_store(task.db), task.bus, task.session_id, ORG)
    with monkeypatch.context() as racing:
        await _racing(task, racing, after)
        assert not await task.turn_ends(Outcome.STEP_LIMIT, work_left=True)

    goal = await task.goal()
    assert goal is not None
    assert (goal.status, goal.continuation_count) == (GoalStatus.CANCELLED, 1)
    assert task.published()[-1]["status"] == "cancelled"


async def test_consumption_recorded_at_the_same_moment_is_all_counted(task: Task) -> None:
    assert await task.turn_ends(Outcome.STEP_LIMIT, work_left=True)
    store = get_goal_store(task.db)

    await asyncio.gather(
        *(store.record_consumption(task.session_id, ORG, 1_000, 0.5) for _ in range(10))
    )

    goal = await task.goal()
    assert goal is not None
    assert (goal.consumed_tokens, goal.consumed_cost_usd) == (10_015, pytest.approx(5.01))
