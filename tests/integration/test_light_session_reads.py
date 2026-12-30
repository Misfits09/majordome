"""A conversation can run to megabytes: it is read and written where it is used, never to learn
who may see a session or to change its title. Real PostgreSQL, through the real application."""

from __future__ import annotations

import os
import time
from collections.abc import Iterator
from typing import Any

import pytest
from api.auth import preview_token
from api.db.models import SessionModel
from api.db.session import current_tenant_org_id
from api.main import app
from fastapi.testclient import TestClient
from sqlalchemy import insert

from specifications.interfaces.llm import ChatMessage
from specifications.interfaces.sandbox import SandboxStatus
from specifications.interfaces.session import SessionRecord
from tests.support.rls import new_id
from tests.support.statements import Statement, recorded_statements

pytestmark = pytest.mark.skipif(not os.getenv("TEST_DATABASE_URL"), reason="needs PostgreSQL")

HEADERS = {
    "X-Tenant-Org-Id": "test_org",
    "X-Tenant-User-Id": "member_user",
    "X-User-Role": "developer",
}
PLAN = "- [ ] a step of the plan\n" * 2_000
# As sessions were stored before messages had an id, an author or a time.
STORED = [
    {"role": "user", "content": "What is in the attic?"},
    {"role": "assistant", "content": "Boxes."},
]


@pytest.fixture
def client() -> Iterator[TestClient]:
    with TestClient(app) as started:
        yield started


def _call(client: TestClient, function: Any, *args: Any) -> Any:
    async def in_org() -> Any:
        current_tenant_org_id.set("test_org")
        return await function(*args)

    return client.portal.call(in_org)  # type: ignore[union-attr]


@pytest.fixture
def session_id(client: TestClient) -> str:
    created = client.post("/v1/sessions", json={"title": "Attic"}, headers=HEADERS)
    assert created.status_code == 200, "the organization and its member exist"
    stored = new_id("sess")

    async def store_one() -> None:
        async with app.state.db_manager.session(tenant_org_id="test_org") as db:
            await db.execute(
                insert(SessionModel).values(
                    id=stored,
                    org_id="test_org",
                    user_id="member_user",
                    title="Attic",
                    source="web_ui",
                    sandbox_status="running",
                    conversation_history=STORED,
                    metadata_json={"plan_md": PLAN, "progress_md": PLAN, "agent_id": "coder"},
                    created_at=int(time.time()),
                    updated_at=int(time.time()),
                )
            )

    _call(client, store_one)
    return stored


def _history_reads(seen: list[Statement], session_id: str) -> int:
    """(The server may resume a turn another test left behind, which reads its own session.)"""
    return sum(s.reads_history and session_id in s.arguments for s in seen)


def _history_written(seen: list[Statement], session_id: str) -> bool:
    return any(
        s.sql.lstrip().startswith("UPDATE sessions")
        and "conversation_history" in s.sql
        and session_id in s.arguments
        for s in seen
    )


def _said(client: TestClient, session_id: str) -> list[str]:
    answer = client.get(f"/v1/sessions/{session_id}", headers=HEADERS)
    assert answer.status_code == 200, answer.text
    return [m["content"] for m in answer.json()["conversation_history"]]


def test_changing_a_session_does_not_carry_its_conversation(
    client: TestClient, session_id: str
) -> None:
    with recorded_statements() as seen:
        renamed = client.patch(
            f"/v1/sessions/{session_id}",
            json={"title": "Cellar", "metadata": {"permission_mode": "plan"}},
            headers=HEADERS,
        )
        pinned = client.patch(
            f"/v1/sessions/{session_id}/flags", json={"is_pinned": True}, headers=HEADERS
        )
        shared = client.post(
            f"/v1/sessions/{session_id}/share", json={"is_shared": True}, headers=HEADERS
        )

    assert [r.status_code for r in (renamed, pinned, shared)] == [200, 200, 200]
    assert _history_reads(seen, session_id) == 0 and not _history_written(seen, session_id)
    after = client.get(f"/v1/sessions/{session_id}", headers=HEADERS).json()
    assert (after["title"], after["is_shared"]) == ("Cellar", True)
    assert after["metadata"]["permission_mode"] == "plan"
    assert [m["content"] for m in after["conversation_history"]] == [
        "What is in the attic?",
        "Boxes.",
    ]


def test_opening_a_session_reads_its_conversation_once(client: TestClient, session_id: str) -> None:
    with recorded_statements() as seen:
        with client.websocket_connect(f"/v1/sessions/{session_id}/ws", headers=HEADERS) as ws:
            sync = ws.receive_json()

    assert [m["content"] for m in sync["session"]["conversation_history"]] == [
        "What is in the attic?",
        "Boxes.",
    ]
    assert _history_reads(seen, session_id) == 1
    assert "plan_md" not in sync["session"]["metadata"]


def test_a_page_of_the_preview_reads_no_conversation(client: TestClient, session_id: str) -> None:
    token, _ = preview_token.mint(session_id, "test_org", "member_user", 3000)
    asked: list[str] = []

    class Running:
        async def get_status(self, asked_for: str) -> Any:
            asked.append(asked_for)
            return SandboxStatus.RUNNING

    before = app.state.sandbox_driver
    app.state.sandbox_driver = Running()
    try:
        with recorded_statements() as seen:
            client.get(f"/v1/preview/{token}/app.js")
    finally:
        app.state.sandbox_driver = before

    assert asked == [session_id]
    assert any("FROM sessions" in s.sql and session_id in s.arguments for s in seen), (
        "it does check that the session is there"
    )
    assert _history_reads(seen, session_id) == 0


def test_the_conversation_is_there_for_the_change_that_uses_it(
    client: TestClient, session_id: str
) -> None:
    def answer(record: SessionRecord) -> None:
        record.conversation_history.append(ChatMessage(role="assistant", content="And a trunk."))

    store = app.state.session_store
    saved = _call(client, store.mutate_session, session_id, "test_org", answer)
    assert [m.content for m in saved.conversation_history][-1] == "And a trunk."
    assert _said(client, session_id) == ["What is in the attic?", "Boxes.", "And a trunk."]

    def replaced(record: SessionRecord) -> None:
        record.conversation_history = [ChatMessage(role="user", content="Start again")]

    _call(client, store.mutate_session, session_id, "test_org", replaced)
    assert _said(client, session_id) == ["Start again"]

    unread = _call(client, store.mutate_session, session_id, "test_org", lambda record: None)
    with pytest.raises(RuntimeError, match="was not read"):
        _ = unread.conversation_history


def test_a_record_read_without_its_conversation_cannot_erase_it(
    client: TestClient, session_id: str
) -> None:
    async def save_what_was_read_lightly() -> None:
        store = app.state.session_store
        record = await store.get_session(session_id, include_history=False)
        record.title = "Loft"
        await store.update_session(record)

    _call(client, save_what_was_read_lightly)
    assert _said(client, session_id) == ["What is in the attic?", "Boxes."]


def test_the_agents_working_files_stay_on_the_server(client: TestClient, session_id: str) -> None:
    one = client.get(f"/v1/sessions/{session_id}", headers=HEADERS)
    listed = client.get("/v1/sessions?limit=100", headers=HEADERS)
    item = next(s for s in listed.json() if s["session_id"] == session_id)
    assert item["metadata"] == {"agent_id": "coder"}
    assert len(str(item)) < 5_000 and "a step of the plan" not in one.text

    # The agent still gets them back: a page that sends back what it was shown erases nothing.
    client.patch(
        f"/v1/sessions/{session_id}", json={"metadata": one.json()["metadata"]}, headers=HEADERS
    )
    stored = _call(client, app.state.session_store.get_session, session_id)
    assert stored.metadata["plan_md"] == PLAN and stored.metadata["progress_md"] == PLAN
