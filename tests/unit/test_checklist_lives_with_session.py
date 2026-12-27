"""The checklist belongs to the session; ``.majordome/PLAN.md`` belongs to the agent."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

from sandbox_driver.exceptions import SandboxNotFoundError
from sandbox_driver.fake_driver import FakeSandboxDriver

from specifications.interfaces.sandbox import ExecResult, SandboxStatus
from tests.turn_harness import TurnOutcome, run_turn

PLAN = ".majordome/PLAN.md"
GOAL = (
    "# Migration\n\nGoal: move to v2.\nDecision: keep the old API for 30 days.\n- [x] inventory\n"
)
TASKS = [
    {"id": "1", "title": "Inventory callers", "status": "completed"},
    {"id": "2", "title": "Write the adapter", "status": "in_progress"},
    {"id": "3", "title": "Switch the callers", "status": "pending"},
    {"id": "4", "title": "Remove the old API", "status": "pending"},
]


class StoppableDriver(FakeSandboxDriver):
    """Like the real drivers, a sandbox that is not running is neither read nor run in."""

    async def _require_running(self, session_id: str) -> None:
        if await self.get_status(session_id) != SandboxStatus.RUNNING:
            raise SandboxNotFoundError("no active sandbox")

    async def read_file(self, session_id: str, path: str, *args: Any, **kwargs: Any) -> str:
        await self._require_running(session_id)
        return await super().read_file(session_id, path, *args, **kwargs)

    async def exec_command(self, session_id: str, *args: Any, **kwargs: Any) -> ExecResult:
        await self._require_running(session_id)
        return await super().exec_command(session_id, *args, **kwargs)


def _checklist() -> tuple[str, dict[str, Any]]:
    return ("update_task_checklist", {"tasks": TASKS})


def _titles(outcome: TurnOutcome) -> list[str]:
    return [task["title"] for task in outcome.session.checklist]


async def test_checklist_alone_leaves_the_sandbox_stopped() -> None:
    outcome = await run_turn("cl_nosandbox", script=[_checklist()], driver=StoppableDriver())

    status = await outcome.driver.get_status("session_cl_nosandbox")
    assert status != SandboxStatus.RUNNING
    assert _titles(outcome) == [task["title"] for task in TASKS]


async def test_the_agents_plan_survives_checklist_updates_and_a_stopped_sandbox() -> None:
    from api.store import InMemorySessionStore

    driver, store = StoppableDriver(), InMemorySessionStore()
    await run_turn(
        "cl_plan",
        script=[("file_write", {"path": PLAN, "content": GOAL}), _checklist()],
        driver=driver,
        store=store,
    )
    assert await driver.read_file("session_cl_plan", PLAN) == GOAL

    await driver.hibernate_sandbox("session_cl_plan")
    # A turn that starts no sandbox must neither lose the stored plan nor start one for it.
    await run_turn("cl_plan", script=[_checklist()], driver=driver, store=store)
    later = await run_turn("cl_plan", driver=driver, store=store)

    notes = later.request_notes(0)
    assert "keep the old API for 30 days" in notes
    assert "[ ] (in progress) Write the adapter" in notes
    assert "[ ] Remove the old API" in notes
    assert await driver.get_status("session_cl_plan") != SandboxStatus.RUNNING


async def test_editing_a_plan_file_never_changes_the_checklist() -> None:
    outcome = await run_turn(
        "cl_edit",
        script=[
            _checklist(),
            ("file_write", {"path": PLAN, "content": "- [ ] tick me\n"}),
            (
                "file_edit",
                {
                    "path": PLAN,
                    "target_block": "- [ ] tick me",
                    "replacement_block": "- [x] tick me",
                },
            ),
            (
                "file_edit",
                {
                    "path": "docs/ROLLOUT_PLAN.md",
                    "target_block": "absent",
                    "replacement_block": "- [x] done",
                },
            ),
            ("file_write", {"path": "docs/ROLLOUT_PLAN.md", "content": "- [x] shipped\n"}),
        ],
    )

    assert _titles(outcome) == [task["title"] for task in TASKS]
    assert all(event.payload["tasks"] == TASKS for event in outcome.events_of("plan_updated"))


def test_the_checklist_decides_what_is_left_to_do() -> None:
    from api.turns.continuation import has_unfinished_work

    from specifications.interfaces.session import SessionRecord

    def left(checklist: list[dict[str, Any]], plan_md: str) -> bool:
        session = SessionRecord(
            session_id="s",
            tenant_org_id="o",
            tenant_user_id="u",
            title="t",
            metadata={"plan_md": plan_md},
            checklist=checklist,
        )
        return has_unfinished_work(SimpleNamespace(session=session))  # type: ignore[arg-type]

    done = [{**task, "status": "completed"} for task in TASKS]
    # An older session's PLAN.md still holds the boxes a checklist once wrote there.
    assert not left(done, "# Task Plan\n\n- [ ] Write the adapter\n")
    assert left(TASKS, "")
    assert left([], "- [ ] the agent's own plan\n")
    # An earlier task's checklist is done; this one is only tracked in PLAN.md.
    assert left(done, "# Plan\n\n- [x] Write the adapter\n- [ ] migrate\n")
    assert not left(done, "- [ ] Write the adapter (in progress)\n- [ ] Write the adapter (failed)")


def test_a_long_checklist_stays_a_bounded_note() -> None:
    from agent_core.checklist import checklist_note

    many = [{"id": str(i), "title": "x" * 5_000, "status": "completed"} for i in range(500)]
    many.append({"id": "last", "title": "still open", "status": "pending"})

    note = checklist_note(many)

    assert len(note) < 8_000
    assert "still open" in note
    assert "461 more tasks not shown" in note
    assert checklist_note(many[:-1]) == ""
