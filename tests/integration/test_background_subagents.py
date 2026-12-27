"""A session's background subagents through the application: who sees and cancels them, what a
Stop says of them, and their cost in the turn that started them, after it ended too."""

from __future__ import annotations

import asyncio
import os
import time
import uuid
from collections.abc import AsyncIterator, Callable, Iterator
from typing import Any

import pytest
from agent_core.orchestrator import AsyncReActOrchestrator
from agent_core.tools.registry import ToolRegistry
from api.db.session import DatabaseSessionManager, current_tenant_org_id
from api.db.store import PostgresSessionStore, TurnTraceStore
from api.events import AsyncIOEventBus
from api.main import app
from api.services.subagent_runs import get_subagent_run_store
from api.turns.runner import execute_turn_background
from fastapi.testclient import TestClient
from sandbox_driver.fake_driver import FakeSandboxDriver
from sqlalchemy import text

from specifications.interfaces.agent import SubagentRunRecord
from specifications.interfaces.events import EventType
from specifications.interfaces.llm import StreamChunk
from specifications.interfaces.session import SessionRecord
from tests.turn_harness import ScriptedModel


def person(user: str, org: str = "bg_org", role: str = "developer") -> dict[str, str]:
    return {"X-Tenant-Org-Id": org, "X-Tenant-User-Id": user, "X-User-Role": role}


OWNER = person("owner")


def run_record(org: str, session_id: str, subagent_id: str, status: str) -> SubagentRunRecord:
    now = int(time.time())
    return SubagentRunRecord(
        id=f"run_{uuid.uuid4().hex[:12]}",
        org_id=org,
        session_id=session_id,
        subagent_id=subagent_id,
        role="researcher",
        task="Watch the queue " * 50,
        status=status,
        background=True,
        created_at=now,
        updated_at=now,
    )


@pytest.fixture
def client() -> Iterator[TestClient]:
    with TestClient(app) as c:
        app.state.db_manager = None
        yield c


def test_only_who_works_in_the_session_sees_and_cancels_its_background_subagents(
    client: TestClient,
) -> None:
    session_id = client.post("/v1/sessions", json={"title": "bg"}, headers=OWNER).json()[
        "session_id"
    ]
    # Runs of another replica: this process holds no task of theirs.
    store = get_subagent_run_store(None)
    for subagent_id, status in (("sub_a", "running"), ("sub_b", "queued"), ("sub_c", "completed")):
        asyncio.run(store.save_run(run_record("bg_org", session_id, subagent_id, status)))
    url = f"/v1/sessions/{session_id}/background-subagents"

    listed = client.get(url, headers=OWNER).json()
    assert [(r["subagent_id"], r["status"]) for r in listed] == [
        ("sub_a", "running"),
        ("sub_b", "queued"),
    ]
    assert len(listed[0]["task"]) == 200
    assert client.get(url, headers=person("owner", "other_org")).status_code == 404
    for stranger in (person("colleague"), person("owner", role="readonly")):
        assert client.delete(url, headers=stranger).status_code == 403
    assert len(client.get(url, headers=OWNER).json()) == 2

    # A Stop leaves them running and names them.
    assert client.delete(f"/v1/sessions/{session_id}/turns", headers=OWNER).status_code == 200
    events, _ = app.state.event_bus.replay_since(session_id, 0)
    stopped = [e for e in events if e.event_type is EventType.STATUS_CHANGED][-1]
    assert stopped.payload["background_subagents"] == [
        {"subagent_id": "sub_a", "role": "researcher"},
        {"subagent_id": "sub_b", "role": "researcher"},
    ]

    assert client.delete(url, headers=OWNER).json() == {"cancelled": ["sub_a", "sub_b"]}
    assert client.get(url, headers=OWNER).json() == []
    stored = asyncio.run(store.get_run("bg_org", session_id, "sub_a"))
    assert stored is not None and stored.status == "cancelled" and stored.result is not None


# --- PostgreSQL ----------------------------------------------------------------------------------


@pytest.fixture
async def db_manager(require_database: Callable[[Exception, str], None]) -> AsyncIterator[Any]:
    url = os.getenv("TEST_DATABASE_URL")
    if not url:
        pytest.skip("TEST_DATABASE_URL not configured")
    manager = DatabaseSessionManager(url)
    try:
        async with manager.session() as session:
            await session.execute(text("SELECT 1"))
    except Exception as err:
        require_database(err, url)
    yield manager
    await manager.close()


async def test_stored_active_runs_are_listed_for_their_organization_only(db_manager: Any) -> None:
    store = get_subagent_run_store(db_manager)
    session_id = f"sess_bg_{uuid.uuid4().hex[:8]}"
    await PostgresSessionStore(db_manager).create_session(
        SessionRecord(
            session_id=session_id, tenant_org_id="default_org", tenant_user_id="u", title="bg"
        )
    )
    for subagent_id, status in (("sub_a", "running"), ("sub_b", "queued"), ("sub_c", "failed")):
        await store.save_run(run_record("default_org", session_id, subagent_id, status))

    active = await store.list_active("default_org", session_id)

    assert sorted(run.subagent_id for run in active) == ["sub_a", "sub_b"]
    assert await store.list_active("other_org", session_id) == []


class BackgroundModel(ScriptedModel):
    """The turn delegates in the background and answers; the child answers when released."""

    release: asyncio.Event

    async def chat_stream(self, request: Any) -> AsyncIterator[StreamChunk]:
        child = any((m.content or "").startswith("Delegated task:") for m in request.messages)
        if child:
            await self.release.wait()
            yield StreamChunk(
                text_delta="Nothing queued.",
                is_finished=True,
                token_usage={"prompt_tokens": 5_000_000, "completion_tokens": 300},
            )
            return
        async for chunk in super().chat_stream(request):
            yield chunk


async def test_a_background_subagents_cost_counts_in_its_turn_after_it_ended(
    db_manager: Any,
) -> None:
    session_id = f"sess_bg_{uuid.uuid4().hex[:8]}"
    store = PostgresSessionStore(db_manager)
    await store.create_session(
        SessionRecord(
            session_id=session_id, tenant_org_id="default_org", tenant_user_id="u", title="bg"
        )
    )
    delegate = {"role": "researcher", "task": "Watch the queue", "background": True}
    model = BackgroundModel(script=[("delegate_subagent", delegate)])
    model.release = asyncio.Event()
    driver = FakeSandboxDriver()
    registry = ToolRegistry(driver=driver, session_id=session_id)
    orchestrator = AsyncReActOrchestrator(gateway=model, registry=registry)
    traces = TurnTraceStore(db_manager)

    async def usage() -> dict[str, Any]:
        (trace,) = await traces.list_for_session(session_id, "default_org")
        return dict(trace.tokens.get("usage") or {})

    token = current_tenant_org_id.set("default_org")
    try:
        await asyncio.wait_for(
            execute_turn_background(
                session_id=session_id,
                prompt="Watch it",
                orchestrator=orchestrator,
                event_bus=AsyncIOEventBus(),
                driver=driver,
                registry=registry,
                store=store,
                db_mgr=db_manager,
            ),
            60,
        )
        before = await usage()
        assert before.get("prompt_tokens", 0) < 5_000_000
        model.release.set()
        async with asyncio.timeout(20):
            while (after := await usage()).get("prompt_tokens", 0) < 5_000_000:  # noqa: ASYNC110
                await asyncio.sleep(0.05)
    finally:
        current_tenant_org_id.reset(token)

    assert after["completion_tokens"] >= before.get("completion_tokens", 0) + 300
    assert after["cost_usd"] > before.get("cost_usd", 0)
