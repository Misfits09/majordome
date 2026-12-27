"""The checklist and the agent's plan survive on PostgreSQL, where nothing is shared in memory."""

from __future__ import annotations

import os

import pytest
from api.db.session import DatabaseSessionManager
from api.db.store import PostgresSessionStore

from tests.turn_harness import run_turn

pytestmark = pytest.mark.skipif(not os.getenv("TEST_DATABASE_URL"), reason="needs PostgreSQL")

TASKS = [
    {"id": "1", "title": "Inventory callers", "status": "completed"},
    {"id": "2", "title": "Switch the callers", "status": "pending"},
]
PLAN = "# Migration\n\nDecision: keep the old API for 30 days.\n"


async def test_the_next_turn_reads_the_checklist_and_the_plan_from_the_database(
    tenant_rows: None,
) -> None:
    store = PostgresSessionStore(DatabaseSessionManager(os.environ["TEST_DATABASE_URL"]))

    first = await run_turn(
        "test_org",
        user="member_user",
        store=store,  # type: ignore[arg-type]
        script=[
            ("file_write", {"path": ".majordome/PLAN.md", "content": PLAN}),
            ("update_task_checklist", {"tasks": TASKS}),
        ],
    )
    await first.driver.hibernate_sandbox("session_test_org")
    later = await run_turn("test_org", user="member_user", store=store, driver=first.driver)  # type: ignore[arg-type]

    saved = await store.get_session("session_test_org", "test_org")
    assert saved is not None and saved.checklist == TASKS
    notes = later.request_notes(0)
    assert "keep the old API for 30 days" in notes and "[ ] Switch the callers" in notes
