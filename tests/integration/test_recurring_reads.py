"""The jobs that run every few seconds, on every replica, read what they use and nothing more, and
a turn's thousandth tool call costs what its first did. Real PostgreSQL."""

from __future__ import annotations

import os
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import replace
from typing import Any

import asyncpg
import pytest
from api.db.models import TurnToolCallModel
from api.db.session import DatabaseSessionManager
from api.db.store import PostgresSessionStore, TurnTraceRecord, TurnTraceStore
from api.events_shared import asyncpg_dsn
from api.services.interrupted_work import SAVED_KEY, save_interrupted_turns
from api.services.turn_trace import INTERRUPTED_TURN_ERROR
from api.services.workspace_release import idle_candidates
from sqlalchemy import func, select

from specifications.interfaces.llm import ChatMessage
from specifications.interfaces.sandbox import SandboxStatus
from specifications.interfaces.session import SessionRecord
from tests.support.rls import (
    TEST_DATABASE_URL,
    add_row,
    assert_cannot_write_into,
    assert_isolated,
    new_id,
    two_orgs,
)
from tests.support.statements import Statement, recorded_statements

ADMIN_URL = os.getenv("ADMIN_DATABASE_URL", "")
pytestmark = pytest.mark.skipif(
    not (TEST_DATABASE_URL and ADMIN_URL), reason="Requires disposable test PostgreSQL"
)


@pytest.fixture
async def db() -> AsyncIterator[DatabaseSessionManager]:
    manager = DatabaseSessionManager(TEST_DATABASE_URL)
    yield manager
    await manager.close()


@pytest.fixture
async def admin() -> AsyncIterator[DatabaseSessionManager]:
    manager = DatabaseSessionManager.for_maintenance(ADMIN_URL)
    yield manager
    await manager.close()


@pytest.fixture
async def server() -> AsyncIterator[asyncpg.Connection]:
    connection = await asyncpg.connect(asyncpg_dsn(ADMIN_URL))
    yield connection
    await connection.close()


async def _session(db: DatabaseSessionManager, org: str, **fields: Any) -> str:
    session_id = new_id("sess")
    await PostgresSessionStore(db).create_session(
        SessionRecord(
            session_id=session_id,
            tenant_org_id=org,
            tenant_user_id=f"u_{org}",
            title="t",
            conversation_history=[ChatMessage(role="user", content="Do it")],
            **fields,
        )
    )
    return session_id


def _trace(org: str, session_id: str, status: str = "running", **fields: Any) -> TurnTraceRecord:
    now = int(time.time())
    ended = None if status == "running" else now
    return TurnTraceRecord(
        **{
            "id": new_id("trace"), "session_id": session_id, "org_id": org, "turn_index": 1,
            "started_at": now - 5, "ended_at": ended, "status": status, "owner_instance": "pod",
            "heartbeat_at": now, "error": INTERRUPTED_TURN_ERROR if ended else None, **fields,
        }
    )  # fmt: skip


def _call(n: int, size: int = 10) -> dict[str, Any]:
    return {"id": f"c{n}", "seq": n, "name": "bash_exec", "result": f"{n} " + "x" * size}


# -- a turn's tool calls ---------------------------------------------------------------------


async def test_the_last_tool_call_of_a_long_turn_writes_what_the_first_did(
    db: DatabaseSessionManager, server: asyncpg.Connection
) -> None:
    org, _ = await two_orgs(db)
    trace = _trace(org, await _session(db, org))
    traces = TurnTraceStore(db)
    await traces.begin(trace)
    written: list[int] = []
    for n in range(300):
        before = await server.fetchval("SELECT pg_current_wal_insert_lsn()")
        await traces.record_tool_call(trace.id, org, _call(n, 4_000))
        written.append(
            await server.fetchval("SELECT pg_current_wal_insert_lsn() - $1::pg_lsn", before)
        )

    first, last = sorted(written[:50])[25], sorted(written[-50:])[25]
    assert last < 3 * first + 10_000, (first, last)

    running = await traces.running_turn(trace.session_id, org)
    assert running is not None and [c["id"] for c in running.tool_calls] == [
        f"c{n}" for n in range(300)
    ]


async def test_the_calls_of_a_turn_are_read_the_same_while_it_runs_cut_off_and_ended(
    db: DatabaseSessionManager, admin: DatabaseSessionManager
) -> None:
    """One begun by the previous release, too: its first calls are in the trace's own list."""
    org, _ = await two_orgs(db)
    trace = _trace(org, await _session(db, org), tool_calls=[_call(1)])
    traces = TurnTraceStore(db)
    await traces.begin(trace)
    for n in (2, 3):
        await traces.record_tool_call(trace.id, org, _call(n))
    expected = [_call(1), _call(2), _call(3)]

    async def read() -> list[list[dict[str, Any]]]:
        one = await traces.get(trace.id, org)
        (listed,) = await traces.list_for_session(trace.session_id, org)
        assert one is not None
        return [one.tool_calls, listed.tool_calls]

    assert await read() == [expected, expected]
    await TurnTraceStore(admin).mark_running_as_interrupted(INTERRUPTED_TURN_ERROR)
    assert await read() == [expected, expected]
    (cut_off,) = [
        t for t in await TurnTraceStore(admin).interrupted_since(0, SAVED_KEY) if t.id == trace.id
    ]
    assert cut_off.tool_calls == expected

    # It was only slow, and ends after all: its own account replaces what was recorded.
    assert await traces.hold(trace.id, org, "pod") == "ours"
    await traces.complete(
        replace(trace, status="completed", ended_at=int(time.time()), tool_calls=expected)
    )
    assert await read() == [expected, expected]
    async with admin.session() as session:
        left = await session.scalar(
            select(func.count()).where(TurnToolCallModel.trace_id == trace.id)
        )
    assert left == 0
    # Recorded late, by a call that outlived its turn: shown once.
    await traces.record_tool_call(trace.id, org, _call(3))
    assert await read() == [expected, expected]


async def test_recorded_calls_belong_to_their_organization(db: DatabaseSessionManager) -> None:
    org_a, org_b = await two_orgs(db)
    trace = _trace(org_a, await _session(db, org_a))
    traces = TurnTraceStore(db)
    await traces.begin(trace)
    await traces.record_tool_call(trace.id, org_a, _call(1))
    await traces.record_tool_call(trace.id, org_b, _call(2))

    await assert_isolated(db, TurnToolCallModel, org_a, org_b)
    await assert_cannot_write_into(
        db, org_b, TurnToolCallModel(trace_id=trace.id, org_id=org_a, call=_call(3))
    )
    own = await _session(db, org_b)
    await traces.begin(theirs := _trace(org_b, own))
    await add_row(db, org_b, TurnToolCallModel(trace_id=theirs.id, org_id=org_b, call=_call(4)))
    stored = await traces.get(trace.id, org_a)
    assert stored is not None and stored.tool_calls == [_call(1)]


# -- recurring jobs --------------------------------------------------------------------------


async def test_a_cut_off_turn_is_read_until_its_work_is_saved_and_never_again(
    db: DatabaseSessionManager, admin: DatabaseSessionManager
) -> None:
    org, _ = await two_orgs(db)
    store, traces = PostgresSessionStore(db), TurnTraceStore(db)
    await save_interrupted_turns(admin, store, None)  # What other tests left.
    # Saved by an earlier release: only the session says so.
    before = _trace(org, new_id("sess"), "interrupted")
    before.session_id = await _session(db, org, metadata={SAVED_KEY: [before.id]})
    cut_off = _trace(org, await _session(db, org), "interrupted", tool_calls=[_call(1)])
    stopped = _trace(org, await _session(db, org), "cancelled", tool_calls=[_call(2)])
    for trace in (before, cut_off, stopped):
        await traces.begin(trace)

    assert await save_interrupted_turns(admin, store, None) == 2
    for trace in (cut_off, stopped):
        record = await store.get_session(trace.session_id, org)
        assert record is not None and record.conversation_history[1].tool_calls == trace.tool_calls

    with recorded_statements() as asked:
        assert await save_interrupted_turns(admin, store, None) == 0
    assert not any(statement.reads_history for statement in asked)
    assert await TurnTraceStore(admin).interrupted_since(0, SAVED_KEY) == []


async def test_only_sessions_with_a_workspace_are_looked_at_for_idleness(
    db: DatabaseSessionManager, admin: DatabaseSessionManager
) -> None:
    org, _ = await two_orgs(db)
    kept = await _session(
        db, org, sandbox_status=SandboxStatus.RUNNING, container_image="img",
        metadata={"sandbox_id": "sb1"},
    )  # fmt: skip
    released = await _session(db, org)
    for session_id in (kept, released):
        trace = _trace(org, session_id, "completed", ended_at=1_000)
        await TurnTraceStore(db).begin(trace)
        await TurnTraceStore(db).begin(replace(trace, id=new_id("trace"), ended_at=2_000))

    activity = await TurnTraceStore(admin).latest_turn_activity()
    assert activity[kept] == 2_000.0 and released not in activity
    with recorded_statements() as asked:
        candidates = [c for c in await idle_candidates(admin) if c.org_id == org]
    (candidate,) = candidates
    assert candidate.session_id == kept
    assert (candidate.sandbox_id, candidate.image) == ("sb1", "img")
    assert not any(statement.reads_history for statement in asked)


async def test_recurring_queries_and_the_session_list_are_served_by_an_index(
    db: DatabaseSessionManager, admin: DatabaseSessionManager, server: asyncpg.Connection
) -> None:
    org, _ = await two_orgs(db)
    store, traces = PostgresSessionStore(db), TurnTraceStore(admin)
    now = int(time.time())

    async def asked_by(action: Callable[[], Awaitable[Any]]) -> Statement:
        with recorded_statements() as asked:
            await action()
        return max(asked, key=lambda statement: len(statement.sql))

    expected = {
        "ix_turn_traces_running": [
            lambda: traces.running_count("pod"),
            traces.active_running_sessions,
            lambda: traces.mark_running_as_interrupted("e", now - 60),
        ],
        "ix_turn_traces_cut_off": [
            lambda: traces.interrupted_since(now - 60, SAVED_KEY),
            lambda: traces.claim_resumable("pod", max_attempts=2, interrupted_after=now, error="e"),
        ],
        "ix_sessions_processing": [lambda: traces.sessions_stuck_processing(older_than=now - 60)],
        "ix_sessions_with_workspace": [
            traces.latest_turn_activity,
            lambda: idle_candidates(admin),
        ],
        "ix_sessions_org_updated": [
            lambda: store.list_sessions_page(org),
            lambda: store.list_sessions_page(org, visible_to_user_id="u", view="personal"),
        ],
    }
    for index, actions in expected.items():
        for action in actions:
            statement = await asked_by(action)  # type: ignore[arg-type]
            plan = await statement.plan(server)
            assert index in plan, f"{statement.sql}\n{plan}"
