"""Finding a person's Slack threads among an organization's sessions, on both stores."""

from __future__ import annotations

import os
import time
import uuid
from collections.abc import AsyncIterator, Callable
from typing import Any
from unittest.mock import AsyncMock

import pytest
from api.db.models import OrganizationModel, UserModel
from api.db.session import DatabaseSessionManager
from api.db.store import PostgresSessionStore
from api.store import InMemorySessionStore
from slack_assistant.policy import SlackOrgPolicy
from slack_harness import make_slack
from sqlalchemy import event, text

from specifications.interfaces.session import (
    SessionRecord,
    SessionSource,
    SessionStoreProtocol,
)

ORG = f"lookup_{uuid.uuid4().hex[:8]}"


@pytest.fixture(params=["memory", "postgres"])
async def store(
    request: pytest.FixtureRequest, require_database: Callable[[Exception, str], None]
) -> AsyncIterator[SessionStoreProtocol]:
    if request.param == "memory":
        yield InMemorySessionStore()
        return
    url = os.getenv("ADMIN_DATABASE_URL", "")
    if not url:
        pytest.skip("ADMIN_DATABASE_URL not configured")
    manager = DatabaseSessionManager(url)
    try:
        await manager.create_tables()
    except Exception as err:
        require_database(err, url)
    async with manager.session() as session:
        await session.merge(OrganizationModel(id=ORG, name=ORG, slug=ORG.replace("_", "-")))
        await session.flush()
        await session.merge(UserModel(id=f"u_{ORG}", org_id=ORG, email=f"{ORG}@x.test", name="U"))
    yield PostgresSessionStore(manager)
    async with manager.session() as session:
        await session.execute(text("DELETE FROM sessions WHERE org_id = :org"), {"org": ORG})
    await manager.close()


async def _session(store: SessionStoreProtocol, name: str, **fields: Any) -> str:
    now = int(time.time())
    record = SessionRecord(
        session_id=f"slack_{name}_{uuid.uuid4().hex[:6]}",
        tenant_org_id=ORG,
        tenant_user_id=f"u_{ORG}",
        title=name,
        **{"source": SessionSource.SLACK, "created_at": now, "updated_at": now, **fields},
    )
    await store.create_session(record)
    return record.session_id


async def test_status_finds_my_threads_whatever_the_organization_did_since(
    store: SessionStoreProtocol,
) -> None:
    mine = {"slack_user_id": "U1", "slack_channel_id": "C1"}
    old = int(time.time()) - 5000
    running = await _session(store, "Mine", metadata=mine, updated_at=old, is_processing=True)
    await _session(store, "Theirs", metadata={"slack_user_id": "U2"})
    await _session(store, "Web", metadata=mine, source=SessionSource.WEB_UI)
    for number in range(210):
        await _session(store, f"Busy {number}", source=SessionSource.WEB_UI)
    assistant = make_slack(
        orchestrator=AsyncMock(),
        session_store=store,
        resolve_slack_policy_fn=AsyncMock(return_value=SlackOrgPolicy()),
    )
    assistant.settings = assistant.settings.model_copy(update={"slack_default_org_id": ORG})
    body = {"user_id": "U1", "team_id": "T1", "channel_id": "C1"}

    status = await assistant._status_text(body)

    assert "Mine" in status and "running" in status
    assert "Theirs" not in status and "Web" not in status

    # Its turn began on another server: the channel's stop command reaches it all the same.
    assistant._may_stop = AsyncMock(return_value=True)  # type: ignore[method-assign]
    assert "Stopped 1" in await assistant._stop_text(body)
    assistant.orchestrator.cancel_turn.assert_awaited_once_with(running)  # type: ignore[attr-defined]


async def test_the_lookup_is_indexed(store: SessionStoreProtocol) -> None:
    if not isinstance(store, PostgresSessionStore):
        pytest.skip("indexes are PostgreSQL's")
    seen: list[tuple[str, Any]] = []
    engine = store.manager.engine.sync_engine

    def record(_c: Any, _cur: Any, statement: str, parameters: Any, *_: Any) -> None:
        if "FROM sessions" in statement:
            seen.append((statement, parameters))

    event.listen(engine, "before_cursor_execute", record)
    try:
        await store.find_sessions(ORG, SessionSource.SLACK, {"slack_user_id": "U1"})
    finally:
        event.remove(engine, "before_cursor_execute", record)
    statement, parameters = seen[-1]
    async with store.manager.session() as session:
        await session.execute(text("SET LOCAL enable_seqscan = off"))
        connection = await session.connection()
        plan = await connection.exec_driver_sql(f"EXPLAIN {statement}", parameters)
        shown = "\n".join(row[0] for row in plan)
    assert "ix_sessions_slack" in shown and "slack_user_id" in shown
