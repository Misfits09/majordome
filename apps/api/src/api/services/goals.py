"""Durable session goals and safety budgets storage."""

from __future__ import annotations

import time
import uuid
from collections.abc import Callable
from dataclasses import replace
from typing import Any

from sqlalchemy import delete, select

from api.db.models import SessionGoalModel
from specifications.interfaces.event_payloads import GoalUpdatedPayload
from specifications.interfaces.events import EventBusProtocol, EventType, SessionEvent
from specifications.interfaces.session import GoalStatus, GoalStoreProtocol, SessionGoal

# A budget is called out to the person once this much of it is used.
_WARN_AT = 0.8


def _used(goal: SessionGoal) -> list[tuple[str, float, float, str]]:
    """Each cap the goal has: what it bounds, how much is used, how much is allowed, the unit."""
    used: list[tuple[str, float, float, str]] = []
    if goal.max_wall_time_seconds and goal.created_at:
        minutes = (time.time() - goal.created_at) / 60
        used.append(("Time", minutes, goal.max_wall_time_seconds / 60, "minutes"))
    if goal.max_total_tokens:
        used.append(("Token", goal.consumed_tokens, goal.max_total_tokens, "tokens"))
    if goal.max_cost_usd:
        used.append(("Cost", goal.consumed_cost_usd, goal.max_cost_usd, "USD"))
    return used


def budget_state(goal: SessionGoal) -> tuple[bool, str | None]:
    """Whether a cap is reached (no further continuation), and what to say about the budgets."""
    for name, used, allowed, unit in _used(goal):
        if used >= allowed:
            return True, f"{name} budget used up: {used:,.0f} of {allowed:,.0f} {unit}"
    if goal.max_continuations and goal.continuation_count >= goal.max_continuations:
        return True, f"Max continuations reached: {goal.continuation_count}"
    for name, used, allowed, unit in _used(goal):
        if used >= _WARN_AT * allowed:
            share = int(100 * used / allowed)
            return False, f"{name} budget at {share}%: {used:,.0f} of {allowed:,.0f} {unit}"
    return False, None


def goal_payload(goal: SessionGoal) -> GoalUpdatedPayload:
    """What ``goal_updated`` and the connect snapshot say of a long task."""
    return GoalUpdatedPayload(
        goal_id=goal.id,
        description=goal.description,
        status=goal.status.value,
        consumed_tokens=goal.consumed_tokens,
        consumed_cost_usd=goal.consumed_cost_usd,
        continuation_count=goal.continuation_count,
        max_continuations=goal.max_continuations,
        max_total_tokens=goal.max_total_tokens,
        max_wall_time_seconds=goal.max_wall_time_seconds,
        started_at=goal.created_at,
        warning=budget_state(goal)[1],
        stop_condition=goal.stop_condition,
    )


async def active_goal(
    store: GoalStoreProtocol, session_id: str, tenant_org_id: str
) -> GoalUpdatedPayload | None:
    """The session's long task, when it may still continue by itself."""
    goal = await store.get_goal(session_id, tenant_org_id)
    return goal_payload(goal) if goal and goal.status == GoalStatus.ACTIVE else None


async def publish_goal(bus: EventBusProtocol, goal: SessionGoal) -> None:
    await bus.publish(
        SessionEvent(
            session_id=goal.session_id,
            event_type=EventType.GOAL_UPDATED,
            payload=dict(goal_payload(goal)),
        )
    )


async def _move(
    store: GoalStoreProtocol,
    bus: EventBusProtocol | None,
    session_id: str,
    tenant_org_id: str,
    *,
    to: GoalStatus,
    unless: tuple[GoalStatus, ...],
) -> SessionGoal | None:
    """Give the goal a status unless it has one of ``unless``, and announce it if it changed."""
    changed = False

    def move(goal: SessionGoal) -> None:
        nonlocal changed
        changed = goal.status not in unless
        if changed:
            goal.status = to
            if to == GoalStatus.COMPLETED:
                goal.completed_at = int(time.time())

    goal = await store.mutate_goal(session_id, tenant_org_id, move)
    if goal is not None and changed and bus is not None:
        await publish_goal(bus, goal)
    return goal


async def close_goal(
    store: GoalStoreProtocol, bus: EventBusProtocol, session_id: str, tenant_org_id: str
) -> None:
    """The long task is over, or a new one begins: the next one to reach the step limit gets
    budgets of its own, whatever became of this one."""
    done = GoalStatus.COMPLETED
    await _move(store, bus, session_id, tenant_org_id, to=done, unless=(done,))


_ENDED = (GoalStatus.COMPLETED, GoalStatus.FAILED, GoalStatus.CANCELLED)


async def pause_goal(
    store: GoalStoreProtocol, bus: EventBusProtocol | None, session_id: str, tenant_org_id: str
) -> None:
    """Nothing will carry the long task on by itself: it stops being shown as running, and
    keeps its budgets for a turn the platform starts later."""
    paused = GoalStatus.PAUSED
    await _move(store, bus, session_id, tenant_org_id, to=paused, unless=(paused, *_ENDED))


async def cancel_goal(
    store: GoalStoreProtocol, bus: EventBusProtocol | None, session_id: str, tenant_org_id: str
) -> SessionGoal | None:
    """The long task does not continue by itself until someone asks for something again."""
    return await _move(
        store, bus, session_id, tenant_org_id, to=GoalStatus.CANCELLED, unless=_ENDED
    )


async def resume_goal(store: GoalStoreProtocol, session_id: str, tenant_org_id: str) -> None:
    """The platform woke a paused task: it goes on with what is left of its budgets."""

    def resume(goal: SessionGoal) -> None:
        if goal.status == GoalStatus.PAUSED:
            goal.status = GoalStatus.ACTIVE

    await store.mutate_goal(session_id, tenant_org_id, resume)


async def count_continuation(
    store: GoalStoreProtocol, session_id: str, tenant_org_id: str
) -> SessionGoal | None:
    """One more turn for the long task, or None when it was cancelled or ended meanwhile."""

    def count(goal: SessionGoal) -> None:
        if goal.status == GoalStatus.ACTIVE:
            goal.continuation_count += 1

    goal = await store.mutate_goal(session_id, tenant_org_id, count)
    return goal if goal is not None and goal.status == GoalStatus.ACTIVE else None


async def _consume(
    store: GoalStoreProtocol, session_id: str, tenant_org_id: str, tokens: int, cost_usd: float
) -> tuple[SessionGoal | None, bool, str | None]:
    """``record_consumption`` of every store: the check and the sum under the store's lock."""
    exceeded, said = True, None

    def consume(goal: SessionGoal) -> None:
        nonlocal exceeded, said
        if goal.status != GoalStatus.ACTIVE:
            said = f"Goal is not active ({goal.status.value})"
            return
        goal.consumed_tokens += tokens
        goal.consumed_cost_usd += cost_usd
        exceeded, said = budget_state(goal)
        if exceeded:
            goal.status = GoalStatus.FAILED

    goal = await store.mutate_goal(session_id, tenant_org_id, consume)
    return goal, exceeded, said if goal is not None else "No goal found"


def _to_goal(row: SessionGoalModel) -> SessionGoal:
    return SessionGoal(
        id=row.id,
        session_id=row.session_id,
        tenant_org_id=row.org_id,
        description=row.description,
        status=GoalStatus(row.status),
        max_wall_time_seconds=row.max_wall_time_seconds,
        max_total_tokens=row.max_total_tokens,
        max_cost_usd=row.max_cost_usd,
        consumed_tokens=row.consumed_tokens,
        consumed_cost_usd=row.consumed_cost_usd,
        continuation_count=row.continuation_count,
        max_continuations=row.max_continuations,
        stop_condition=row.stop_condition,
        created_at=row.created_at,
        updated_at=row.updated_at,
        completed_at=row.completed_at,
    )


class InMemoryGoalStore(GoalStoreProtocol):
    """In-memory store for session goals during tests and development."""

    def __init__(self) -> None:
        self._goals: dict[tuple[str, str], SessionGoal] = {}

    async def create_goal(self, goal: SessionGoal) -> None:
        key = (goal.tenant_org_id, goal.session_id)
        self._goals[key] = replace(goal)

    async def get_goal(self, session_id: str, tenant_org_id: str) -> SessionGoal | None:
        goal = self._goals.get((tenant_org_id, session_id))
        return replace(goal) if goal else None

    async def mutate_goal(
        self, session_id: str, tenant_org_id: str, mutate: Callable[[SessionGoal], None]
    ) -> SessionGoal | None:
        goal = self._goals.get((tenant_org_id, session_id))
        if goal is None:
            return None
        mutate(goal)
        goal.updated_at = int(time.time())
        return replace(goal)

    async def record_consumption(
        self, session_id: str, tenant_org_id: str, tokens: int, cost_usd: float
    ) -> tuple[SessionGoal | None, bool, str | None]:
        return await _consume(self, session_id, tenant_org_id, tokens, cost_usd)


class PostgresGoalStore(GoalStoreProtocol):
    """PostgreSQL RLS-scoped storage for session goals."""

    def __init__(self, db_manager: Any) -> None:
        self._db = db_manager

    async def create_goal(self, goal: SessionGoal) -> None:
        now = int(time.time())
        row = SessionGoalModel(
            id=goal.id or f"goal_{uuid.uuid4().hex[:24]}",
            session_id=goal.session_id,
            org_id=goal.tenant_org_id,
            description=goal.description,
            status=goal.status.value,
            max_wall_time_seconds=goal.max_wall_time_seconds,
            max_total_tokens=goal.max_total_tokens,
            max_cost_usd=goal.max_cost_usd,
            consumed_tokens=goal.consumed_tokens,
            consumed_cost_usd=goal.consumed_cost_usd,
            continuation_count=goal.continuation_count,
            max_continuations=goal.max_continuations,
            stop_condition=goal.stop_condition,
            created_at=goal.created_at or now,
            updated_at=goal.updated_at or now,
            completed_at=goal.completed_at,
        )
        async with self._db.session(tenant_org_id=goal.tenant_org_id) as session:
            await session.execute(
                delete(SessionGoalModel).where(
                    SessionGoalModel.session_id == goal.session_id,
                    SessionGoalModel.org_id == goal.tenant_org_id,
                )
            )
            session.add(row)
            await session.commit()

    async def get_goal(self, session_id: str, tenant_org_id: str) -> SessionGoal | None:
        async with self._db.session(tenant_org_id=tenant_org_id) as session:
            stmt = select(SessionGoalModel).where(
                SessionGoalModel.session_id == session_id,
                SessionGoalModel.org_id == tenant_org_id,
            )
            row = (await session.scalars(stmt)).first()
            return _to_goal(row) if row else None

    async def mutate_goal(
        self, session_id: str, tenant_org_id: str, mutate: Callable[[SessionGoal], None]
    ) -> SessionGoal | None:
        async with self._db.session(tenant_org_id=tenant_org_id) as session:
            stmt = (
                select(SessionGoalModel)
                .where(
                    SessionGoalModel.session_id == session_id,
                    SessionGoalModel.org_id == tenant_org_id,
                )
                .with_for_update()
            )
            row = (await session.scalars(stmt)).first()
            if row is None:
                return None
            goal = _to_goal(row)
            mutate(goal)
            row.status = goal.status.value
            row.consumed_tokens = goal.consumed_tokens
            row.consumed_cost_usd = goal.consumed_cost_usd
            row.continuation_count = goal.continuation_count
            row.updated_at = goal.updated_at = int(time.time())
            row.completed_at = goal.completed_at
            await session.commit()
            return goal

    async def record_consumption(
        self, session_id: str, tenant_org_id: str, tokens: int, cost_usd: float
    ) -> tuple[SessionGoal | None, bool, str | None]:
        return await _consume(self, session_id, tenant_org_id, tokens, cost_usd)
