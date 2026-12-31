"""Automatic turn continuation when long-running session goals remain incomplete."""

from __future__ import annotations

import logging
import re
import uuid
from typing import TYPE_CHECKING, Any

from agent_core.checklist import OPEN_STATUSES, unfinished_notice

from api.services.goals import (
    InMemoryGoalStore,
    PostgresGoalStore,
    close_goal,
    count_continuation,
    publish_goal,
    resume_goal,
)
from api.services.settings import effective_settings
from api.turns.outcome import Outcome
from specifications.interfaces.events import EventType, SessionEvent
from specifications.interfaces.session import GoalStatus, GoalStoreProtocol, SessionGoal

if TYPE_CHECKING:
    from api.turns.context import TurnContext, TurnRequest

logger = logging.getLogger(__name__)

_in_memory_goals = InMemoryGoalStore()

# What a checklist once wrote behind a task's title in PLAN.md.
_PLAN_STATUS = re.compile(r"\s*\((?:in progress|failed)\)\s*$")


def get_goal_store(db_mgr: Any) -> GoalStoreProtocol:
    return PostgresGoalStore(db_mgr) if db_mgr is not None else _in_memory_goals


def has_unfinished_work(ctx: TurnContext) -> bool:
    """Whether the session still has pending or in-progress checklist or plan tasks.

    The conversation only speaks for a session that never had a checklist.
    """
    checklist = [t for t in ctx.session.checklist if isinstance(t, dict)]
    if any(t.get("status") in OPEN_STATUSES for t in checklist):
        return True
    meta = ctx.session.metadata if isinstance(ctx.session.metadata, dict) else {}
    if _open_in_plan(str(meta.get("plan_md") or ""), checklist):
        return True
    return not checklist and unfinished_notice(ctx.session.conversation_history) is not None


def _task_name(text: object) -> str:
    return " ".join(_PLAN_STATUS.sub("", str(text or "")).split())


def _open_in_plan(plan_md: str, checklist: list[dict[str, Any]]) -> bool:
    """Whether PLAN.md holds an unchecked box for something the checklist does not list.

    The checklist decides for the tasks it lists: a session from before it stopped writing
    PLAN.md still holds their boxes there, unchecked for good.
    """
    listed = {_task_name(t.get("title") or t.get("id")) for t in checklist}
    return any(
        "[ ]" in line and _task_name(line.split("[ ]", 1)[1]) not in listed
        for line in plan_md.splitlines()
    )


async def start_task(req: TurnRequest, tenant_org_id: str) -> None:
    """Someone asked for something: what an earlier long task used is not counted against it."""
    await close_goal(get_goal_store(req.db_mgr), req.event_bus, req.session_id, tenant_org_id)


async def check_and_schedule_continuation(ctx: TurnContext) -> bool:
    """If turn budget exceeded with unfinished work, schedule the next turn within safety budgets."""
    outcome = ctx.state.outcome
    if outcome not in (Outcome.COMPLETED, Outcome.STEP_LIMIT):
        return False
    goal_store = get_goal_store(ctx.req.db_mgr)
    if not has_unfinished_work(ctx):
        await close_goal(goal_store, ctx.req.event_bus, ctx.session_id, ctx.session.tenant_org_id)
        return False
    if outcome is not Outcome.STEP_LIMIT:
        return False

    goal = await goal_store.get_goal(ctx.session_id, ctx.session.tenant_org_id)
    # A goal that failed or was cancelled stays so until someone asks for something again.
    if goal is None or goal.status == GoalStatus.COMPLETED:
        goal = await _new_goal(ctx, goal_store)
        if goal is None:
            return False
    elif goal.status == GoalStatus.PAUSED:
        await resume_goal(goal_store, ctx.session_id, ctx.session.tenant_org_id)

    trace = ctx.state.trace
    tokens = (trace.prompt_tokens + trace.completion_tokens) if trace else 0
    cost = trace.cost_usd if trace else 0.0
    goal, exceeded, warning = await goal_store.record_consumption(
        ctx.session_id, ctx.session.tenant_org_id, tokens, cost
    )
    if goal is None:
        return False
    if exceeded:
        logger.warning(
            "Goal budget exceeded for %s (%s); stopping automatic continuation",
            ctx.session_id,
            warning,
        )
        await publish_goal(ctx.req.event_bus, goal)
        return False

    # Someone may have cancelled the task since: that decides, not what was read above.
    goal = await count_continuation(goal_store, ctx.session_id, ctx.session.tenant_org_id)
    if goal is None:
        return False
    await publish_goal(ctx.req.event_bus, goal)
    ctx.state.is_continuation = True

    await ctx.req.event_bus.publish(
        SessionEvent(
            session_id=ctx.session_id,
            event_type=EventType.CONTINUATION_SCHEDULED,
            payload={
                "continuation_index": goal.continuation_count,
                "max_continuations": goal.max_continuations,
                "reason": "Turn step limit reached with unfinished tasks in PLAN.md",
                "goal_id": goal.id,
            },
        )
    )
    from api.turns.tasks import spawn_follow_up

    await spawn_follow_up(
        ctx.req,
        "Continue execution of unfinished tasks from .majordome/PLAN.md and .majordome/PROGRESS.md.",
        model=ctx.effective_model,
    )
    return True


async def _new_goal(ctx: TurnContext, goal_store: GoalStoreProtocol) -> SessionGoal | None:
    """The budgets of a long task that starts now, or None when continuation is off."""
    budgets = await effective_settings(ctx.req.db_mgr, ctx.session.tenant_org_id, "budgets")
    max_continuations = int(budgets["max_continuations"])
    if max_continuations <= 0:
        return None
    # Dollars are bounded by spend limits (a ``session`` period caps one session) at every
    # model call; a goal bounds tokens, time and turns.
    goal = SessionGoal(
        id=f"goal_{uuid.uuid4().hex[:16]}",
        session_id=ctx.session_id,
        tenant_org_id=ctx.session.tenant_org_id,
        description=ctx.session.title or "Complete session tasks",
        status=GoalStatus.ACTIVE,
        max_continuations=max_continuations,
        max_total_tokens=int(budgets["goal_max_total_tokens"]) or None,
        max_wall_time_seconds=int(budgets["goal_max_wall_time_minutes"]) * 60 or None,
    )
    await goal_store.create_goal(goal)
    return goal
