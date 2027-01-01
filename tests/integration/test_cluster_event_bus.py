"""Replicas share one event stream, one sequence and each other's decisions.

These run against real PostgreSQL ``LISTEN``/``NOTIFY``. Each ``PostgresEventBus`` is a
separate "replica" with its own listener connection and its own in-process state; one test
also publishes from a genuinely separate OS process.
"""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
import time
import uuid
from collections.abc import AsyncIterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import asyncpg
import pytest
from agent_core.orchestrator import AsyncReActOrchestrator
from agent_core.tools.registry import ToolRegistry
from agent_core.turn_stop import TurnStop
from api import events_shared
from api.bootstrap.core import assemble_core
from api.db.models import OrganizationModel
from api.db.session import DatabaseSessionManager, current_tenant_org_id
from api.db.store import PostgresSessionStore, TurnTraceRecord, TurnTraceStore
from api.events_shared import PostgresEventBus, asyncpg_dsn
from api.services import cluster
from api.services.cluster import ClusterRelay, ClusterSessionLocks
from api.services.pending_gates import pending_gates
from api.services.shutdown import was_taken_over
from api.services.transcript import InMemoryTranscriptStore
from api.services.turn_trace import (
    LEASE_TTL_SECONDS,
)
from api.turns.gates import take_stored_question
from api.turns.running import _active_running_turns
from fastapi import FastAPI
from sqlalchemy import event as sqlalchemy_event
from sqlalchemy import make_url, text

from specifications.interfaces.agent import (
    AnswerNotTakenError,
    ApprovalRequest,
    InteractiveQuestion,
    RunningTurnLive,
)
from specifications.interfaces.events import EventType, SessionEvent
from specifications.interfaces.llm import ChatMessage, LLMGatewayProtocol
from specifications.interfaces.session import SessionRecord
from tests.support.replicas import eventually

TEST_DB_URL = os.getenv("TEST_DATABASE_URL", "")
REPO_ROOT = Path(__file__).resolve().parents[2]

pytestmark = pytest.mark.skipif(not TEST_DB_URL, reason="TEST_DATABASE_URL not configured")


@pytest.fixture
async def manager() -> AsyncIterator[DatabaseSessionManager]:
    db = DatabaseSessionManager(TEST_DB_URL)
    yield db
    await db.close()


async def _replica(manager: DatabaseSessionManager) -> PostgresEventBus:
    bus = PostgresEventBus(manager, asyncpg_dsn(TEST_DB_URL))
    await bus.start()
    return bus


@pytest.fixture
async def pair(
    manager: DatabaseSessionManager,
) -> AsyncIterator[tuple[PostgresEventBus, PostgresEventBus]]:
    first, second = await _replica(manager), await _replica(manager)
    yield first, second
    await first.close()
    await second.close()


async def _bind_organization(manager: DatabaseSessionManager) -> str:
    """A request's organization, as every caller of a turn's gates has one bound."""
    org = f"org_bus_{uuid.uuid4().hex[:8]}"
    async with manager.session(tenant_org_id=org) as session:
        session.add(OrganizationModel(id=org, name=org, slug=org.replace("_", "-")))
    current_tenant_org_id.set(org)  # a test runs in its own context
    return org


async def _drop_lock_connection(manager: DatabaseSessionManager, session_id: str) -> None:
    """End, at the server, the connection that holds the session's lock (as a failover does)."""
    async with manager.session() as session:
        ended = await session.scalar(
            text(
                "SELECT count(pg_terminate_backend(pid)) FROM pg_locks WHERE locktype = 'advisory' "
                "AND ((classid::bigint << 32) | objid::bigint) = hashtextextended(:sid, 0)"
            ),
            {"sid": session_id},
        )
    assert ended == 1


def _sid() -> str:
    return f"sess_{uuid.uuid4().hex[:10]}"


def _token(session_id: str, text_: str) -> SessionEvent:
    return SessionEvent(session_id=session_id, event_type=EventType.TOKEN, payload={"text": text_})


async def _next(queue: asyncio.Queue[SessionEvent], seconds: float = 5.0) -> SessionEvent:
    return await asyncio.wait_for(queue.get(), seconds)


@pytest.mark.asyncio
async def test_a_subscriber_on_one_replica_sees_events_published_on_another(
    pair: tuple[PostgresEventBus, PostgresEventBus],
) -> None:
    pod_a, pod_b = pair  # the WebSocket is on A, the turn runs on B
    sid = _sid()
    queue, close = pod_a.open_queue(sid)
    try:
        await pod_b.publish(_token(sid, "hello"))
        received = await _next(queue)
    finally:
        close()

    assert received.payload == {"text": "hello"} and received.event_type == EventType.TOKEN
    assert received.session_id == sid


@pytest.mark.asyncio
async def test_all_replicas_number_a_sessions_events_from_one_sequence(
    pair: tuple[PostgresEventBus, PostgresEventBus],
) -> None:
    pod_a, pod_b = pair
    sid = _sid()
    queue, close = pod_a.open_queue(sid)
    try:
        for index in range(3):
            await pod_a.publish(_token(sid, f"a{index}"))
        for index in range(2):
            await pod_b.publish(_token(sid, f"b{index}"))
        seen = [await _next(queue) for _ in range(5)]
    finally:
        close()

    assert sorted(event.seq for event in seen) == [1, 2, 3, 4, 5]
    assert pod_a.latest_seq(sid) == 5


@pytest.mark.asyncio
async def test_a_replica_adopts_the_shared_sequence_before_serving_a_session(
    pair: tuple[PostgresEventBus, PostgresEventBus],
) -> None:
    pod_a, pod_b = pair
    sid = _sid()
    for index in range(4):
        await pod_b.publish(_token(sid, str(index)))

    assert pod_a.latest_seq(sid) == 0, "A never saw this session"
    await pod_a.attach(sid)

    assert pod_a.latest_seq(sid) == 4
    # A client holding seq 4 from B's stream is up to date; seq 9 (ahead of the cluster) is not.
    assert pod_a.replay_since(sid, 4) == ([], True)
    assert pod_a.replay_since(sid, 9)[1] is False


@pytest.mark.asyncio
async def test_a_resumed_client_replays_events_that_arrived_from_another_replica(
    pair: tuple[PostgresEventBus, PostgresEventBus],
) -> None:
    pod_a, pod_b = pair
    sid = _sid()
    queue, close = pod_a.open_queue(sid)
    try:
        for index in range(3):
            await pod_b.publish(_token(sid, str(index)))
        for _ in range(3):
            await _next(queue)
    finally:
        close()

    events, continuous = pod_a.replay_since(sid, 1)

    assert continuous and [e.payload["text"] for e in events] == ["1", "2"]


@pytest.mark.asyncio
async def test_events_larger_than_a_notify_payload_arrive_intact(
    pair: tuple[PostgresEventBus, PostgresEventBus],
) -> None:
    pod_a, pod_b = pair
    sid = _sid()
    big = "x" * 120_000 + "é✓" * 50  # many NOTIFY frames, multi-byte characters
    queue, close = pod_a.open_queue(sid)
    try:
        await pod_b.publish(
            SessionEvent(session_id=sid, event_type=EventType.FILE_DIFF, payload={"diff": big})
        )
        received = await _next(queue)
    finally:
        close()

    assert received.payload["diff"] == big


@pytest.mark.asyncio
async def test_a_payload_that_doubles_when_escaped_still_reaches_the_other_replica(
    pair: tuple[PostgresEventBus, PostgresEventBus],
) -> None:
    pod_a, pod_b = pair
    sid = _sid()
    # A tool result of JSON text: every quote and backslash is escaped once more in each frame.
    quoted = '{"k":"\\"}' * 2_000 + '"' * 9_000 + "\\" * 9_000 + "é\n" * 500
    queue, close = pod_a.open_queue(sid)
    try:
        await pod_b.publish(_token(sid, quoted))
        received = await _next(queue)
    finally:
        close()

    assert received.payload["text"] == quoted


@pytest.mark.asyncio
async def test_events_published_at_once_arrive_in_their_numbered_order(
    pair: tuple[PostgresEventBus, PostgresEventBus],
) -> None:
    pod_a, pod_b = pair
    sid = _sid()
    await pod_a.attach(sid)
    queue, close = pod_a.open_queue(sid)
    try:
        # Mixed sizes, so a large event's frames are still being sent when a small one is ready.
        await asyncio.gather(
            *(
                (pod_b if n % 3 else pod_a).publish(
                    _token(sid, "x" * (30_000 if n % 7 == 0 else 5))
                )
                for n in range(200)
            )
        )
        received = [(await _next(queue)).seq for _ in range(200)]
    finally:
        close()

    remote_first = [event.seq for event in pod_a.replay_since(sid, 0)[0]]
    assert received == sorted(received)
    assert remote_first == list(range(1, 201))


async def test_turns_streaming_at_once_share_their_commits_and_keep_their_order(
    manager: DatabaseSessionManager, pair: tuple[PostgresEventBus, PostgresEventBus]
) -> None:
    """32 turns on two replicas, all watched from the first; each session also gets events from
    the other replica, so both number the same sessions at the same time."""
    pod_a = pair[0]
    sessions = [_sid() for _ in range(32)]
    queues = {sid: pod_a.open_queue(sid) for sid in sessions}
    commits = 0

    def count(_connection: object) -> None:
        nonlocal commits
        commits += 1

    async def turn(bus: PostgresEventBus, sid: str) -> None:
        for n in range(10):
            await bus.publish(_token(sid, f"{n}"))

    assert manager.engine is not None
    sqlalchemy_event.listen(manager.engine.sync_engine, "commit", count)
    async with asyncio.timeout(30):
        await asyncio.gather(*(turn(bus, sid) for sid in sessions for bus in pair))
    sqlalchemy_event.remove(manager.engine.sync_engine, "commit", count)

    for sid, (queue, close) in queues.items():
        assert [(await _next(queue)).seq for _ in range(20)] == list(range(1, 21)), sid
        close()
    assert commits < 640 / 4, "each event paid for a commit of its own"


async def test_numbers_never_go_back_when_the_database_loses_its_last_commits(
    manager: DatabaseSessionManager, pair: tuple[PostgresEventBus, PostgresEventBus]
) -> None:
    """A client drops an event numbered below the last one it applied."""
    pod_a, pod_b = pair
    sid = _sid()
    watched_here, close_here = pod_a.open_queue(sid)
    watched_there, close_there = pod_b.open_queue(sid)
    for n in range(5):
        await pod_a.publish(_token(sid, str(n)))
    async with manager.session() as session:  # The server crashed before it wrote them down.
        await session.execute(
            text("UPDATE session_event_counters SET last_seq = 2 WHERE session_id = :sid"),
            {"sid": sid},
        )
    await pod_a.publish(_token(sid, "after the crash"))
    await pod_b.publish(_token(sid, "from the other replica"))
    for queue in (watched_here, watched_there):
        assert [(await _next(queue)).seq for _ in range(7)] == [1, 2, 3, 4, 5, 6, 7]
    close_here()
    close_there()


async def test_events_published_while_the_database_is_away_keep_their_order_here(
    manager: DatabaseSessionManager,
    pair: tuple[PostgresEventBus, PostgresEventBus],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pod_a, _ = pair
    sid = _sid()
    queue, close = pod_a.open_queue(sid)
    await pod_a.publish(_token(sid, "before"))
    with monkeypatch.context() as away:

        def refuse(*_: Any, **__: Any) -> Any:
            raise ConnectionError("the database is away")

        away.setattr(manager, "session", refuse)
        await asyncio.gather(*(pod_a.publish(_token(sid, f"away {n}")) for n in range(3)))
    await pod_a.publish(_token(sid, "after"))

    received = [await _next(queue) for _ in range(5)]
    assert [event.seq for event in received] == [1, 2, 3, 4, 5]
    assert [event.payload["text"] for event in (received[0], received[-1])] == ["before", "after"]
    close()


@pytest.mark.asyncio
async def test_a_publishing_replica_does_not_deliver_its_own_event_twice(
    pair: tuple[PostgresEventBus, PostgresEventBus],
) -> None:
    pod_a, _ = pair
    sid = _sid()
    queue, close = pod_a.open_queue(sid)
    try:
        await pod_a.publish(_token(sid, "once"))
        await _next(queue)
        await asyncio.sleep(0.3)
    finally:
        close()

    assert queue.empty()


@pytest.mark.asyncio
async def test_events_published_by_a_separate_process_reach_this_replica(
    pair: tuple[PostgresEventBus, PostgresEventBus],
) -> None:
    pod_a, _ = pair
    sid = _sid()
    script = (
        "import asyncio, os\n"
        "from api.db.session import DatabaseSessionManager\n"
        "from api.events_shared import PostgresEventBus, asyncpg_dsn\n"
        "from specifications.interfaces.events import EventType, SessionEvent\n"
        "async def main():\n"
        "    url = os.environ['TEST_DATABASE_URL']\n"
        "    manager = DatabaseSessionManager(url)\n"
        "    bus = PostgresEventBus(manager, asyncpg_dsn(url))\n"
        "    await bus.start()\n"
        f"    await bus.publish(SessionEvent('{sid}', EventType.STATUS_CHANGED, {{'from': 'process-b'}}))\n"
        "    await bus.close(); await manager.close()\n"
        "asyncio.run(main())\n"
    )
    queue, close = pod_a.open_queue(sid)
    try:
        await asyncio.to_thread(
            subprocess.run,
            [sys.executable, "-c", script],
            cwd=REPO_ROOT,
            env={**os.environ, "PYTHONPATH": os.pathsep.join(sys.path)},
            check=True,
            capture_output=True,
        )
        received = await _next(queue)
    finally:
        close()

    assert received.payload == {"from": "process-b"}


class _Relay:
    """The way to PostgreSQL, whose present connections can go silent without being closed."""

    def __init__(self) -> None:
        self.frozen: set[asyncio.StreamWriter] = set()
        self._open: list[asyncio.StreamWriter] = []

    async def serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        url = make_url(TEST_DB_URL)
        upstream_reader, upstream = await asyncio.open_connection(url.host, url.port)
        self._open += [writer, upstream]

        async def pipe(source: asyncio.StreamReader, sink: asyncio.StreamWriter) -> None:
            while data := await source.read(65536):
                if sink not in self.frozen:
                    sink.write(data)
                    await sink.drain()
            sink.close()

        await asyncio.gather(pipe(reader, upstream), pipe(upstream_reader, writer))

    def freeze(self) -> None:
        self.frozen.update(self._open)

    def close(self) -> None:
        for writer in self._open:
            writer.close()


@pytest.mark.asyncio
async def test_a_listener_that_goes_silent_is_replaced_and_publishing_does_not_wait_on_it(
    manager: DatabaseSessionManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(events_shared, "HEARTBEAT_SECONDS", 1.0)
    monkeypatch.setattr(events_shared, "HEARTBEAT_TIMEOUT_SECONDS", 1.0)
    relay = _Relay()
    server = await asyncio.start_server(relay.serve, "127.0.0.1", 0)
    through = make_url(asyncpg_dsn(TEST_DB_URL)).set(
        host="127.0.0.1", port=server.sockets[0].getsockname()[1]
    )
    pod_a = PostgresEventBus(manager, through.render_as_string(hide_password=False))
    pod_b = await _replica(manager)
    await pod_a.start()
    sid, own = _sid(), _sid()
    queue, close = pod_a.open_queue(sid)
    try:
        relay.freeze()

        async def heard_again() -> bool:
            await pod_b.publish(_token(sid, "still here"))
            return not queue.empty()

        await eventually(heard_again, seconds=15)
        started = time.monotonic()
        for _ in range(5):
            await pod_a.publish(_token(own, "chunk"))
        assert time.monotonic() - started < events_shared.ECHO_TIMEOUT_SECONDS
    finally:
        close()
        await pod_a.close()
        await pod_b.close()
        relay.close()
        server.close()


@pytest.mark.asyncio
async def test_the_listener_reconnects_after_its_connection_is_killed(
    pair: tuple[PostgresEventBus, PostgresEventBus], manager: DatabaseSessionManager
) -> None:
    pod_a, pod_b = pair
    sid = _sid()
    listener = pod_a._listener
    assert listener is not None
    backend_pid = listener.get_server_pid()
    async with manager.session() as session:
        await session.execute(text("SELECT pg_terminate_backend(:pid)"), {"pid": backend_pid})

    queue, close = pod_a.open_queue(sid)
    try:
        async with asyncio.timeout(15):
            while queue.empty():
                await pod_b.publish(_token(sid, "after-reconnect"))
                await asyncio.sleep(0.5)
        received = await _next(queue)
    finally:
        close()

    assert received.payload == {"text": "after-reconnect"}


# -- decisions ----------------------------------------------------------------------------


class _NoModel(LLMGatewayProtocol):
    async def chat_stream(self, request: Any) -> AsyncIterator[Any]:
        raise AssertionError("no model call expected")
        yield

    async def check_budget(self, *_: Any) -> bool:
        return True

    async def record_usage(self, *_: Any, **__: Any) -> None:
        return None


def _orchestrator(bus: PostgresEventBus) -> AsyncReActOrchestrator:
    orchestrator = AsyncReActOrchestrator(gateway=_NoModel(), registry=ToolRegistry())
    orchestrator.cluster_relay = ClusterRelay(bus, orchestrator)
    return orchestrator


@pytest.mark.asyncio
async def test_an_approval_clicked_on_another_replica_unblocks_the_waiting_turn(
    pair: tuple[PostgresEventBus, PostgresEventBus],
    manager: DatabaseSessionManager,
) -> None:
    await _bind_organization(manager)
    bus_a, bus_b = pair
    turn_pod, click_pod = _orchestrator(bus_a), _orchestrator(bus_b)
    sid, action = _sid(), "ap_cluster1"
    wait = asyncio.Event()
    turn_pod.gates.register_approval(
        action, sid, wait, ApprovalRequest(action, "deploy", "ship", "high")
    )

    await click_pod.submit_human_approval(sid, action, True)

    await asyncio.wait_for(wait.wait(), 3)
    assert turn_pod.gates.get_approval_decision(action) is True


@pytest.mark.asyncio
async def test_an_answer_given_on_another_replica_reaches_the_asking_turn(
    pair: tuple[PostgresEventBus, PostgresEventBus],
    manager: DatabaseSessionManager,
) -> None:
    await _bind_organization(manager)
    bus_a, bus_b = pair
    turn_pod, answer_pod = _orchestrator(bus_a), _orchestrator(bus_b)
    sid, qid = _sid(), "q_cluster1"
    wait = asyncio.Event()
    turn_pod.gates.register_question(
        qid, sid, wait, InteractiveQuestion(qid, "Which?", ["fast", "safe"])
    )

    await answer_pod.submit_question_answer(sid, qid, ["safe"], "because")

    await asyncio.wait_for(wait.wait(), 3)
    assert turn_pod.gates.get_question_answer(qid) == (["safe"], "because")


@pytest.mark.asyncio
async def test_a_long_quoted_answer_given_on_another_replica_reaches_the_asking_turn(
    pair: tuple[PostgresEventBus, PostgresEventBus],
    manager: DatabaseSessionManager,
) -> None:
    await _bind_organization(manager)
    bus_a, bus_b = pair
    turn_pod, answer_pod = _orchestrator(bus_a), _orchestrator(bus_b)
    sid, qid = _sid(), "q_cluster_long"
    wait = asyncio.Event()
    turn_pod.gates.register_question(qid, sid, wait, InteractiveQuestion(qid, "Config?", []))
    pasted = '{"key": "a \\"quoted\\" value"}\n' * 900

    await answer_pod.submit_question_answer(sid, qid, [], pasted)

    await asyncio.wait_for(wait.wait(), 3)
    assert turn_pod.gates.get_question_answer(qid) == ([], pasted)


@pytest.mark.asyncio
async def test_a_decision_a_slow_replica_did_not_take_in_time_is_never_acted_on(
    pair: tuple[PostgresEventBus, PostgresEventBus],
    manager: DatabaseSessionManager,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Refused means refused: the replica that gets the message late must not apply it."""
    await _bind_organization(manager)
    monkeypatch.setattr(cluster, "ACK_TIMEOUT_SECONDS", 0.2)
    bus_a, bus_b = pair
    turn_pod, click_pod = _orchestrator(bus_a), _orchestrator(bus_b)
    handle = bus_a._control_handlers["gate"]
    handled = asyncio.Event()

    async def late(body: dict[str, Any]) -> None:
        await asyncio.sleep(0.8)
        await handle(body)
        handled.set()

    bus_a.on_control("gate", late)
    sid, action = _sid(), "ap_cluster_slow"
    wait = asyncio.Event()
    turn_pod.gates.register_approval(
        action, sid, wait, ApprovalRequest(action, "deploy", "ship", "high")
    )

    with pytest.raises(KeyError):
        await click_pod.submit_human_approval(sid, action, True)
    await asyncio.wait_for(handled.wait(), 3)

    assert not wait.is_set()
    async with manager.session(tenant_org_id=current_tenant_org_id.get()) as session:
        assert await session.scalar(text("SELECT count(*) FROM relayed_decisions")) == 0


@pytest.mark.asyncio
async def test_a_stored_question_starts_no_second_turn_while_the_asking_one_is_alive(
    manager: DatabaseSessionManager,
) -> None:
    org = await _bind_organization(manager)
    sid, trace_id = _sid(), f"trace_{uuid.uuid4().hex[:10]}"
    await PostgresSessionStore(manager).create_session(
        SessionRecord(session_id=sid, tenant_org_id=org, tenant_user_id=f"user_{org}", title="t")
    )
    traces = TurnTraceStore(manager)
    now = int(time.time())
    await traces.begin(
        TurnTraceRecord(
            id=trace_id,
            session_id=sid,
            org_id=org,
            turn_index=1,
            started_at=now,
            ended_at=None,
            status="running",
            owner_instance="another-replica",
            heartbeat_at=now,
        )
    )
    await traces.set_pending_decision(trace_id, org, {"question_id": "q_alive"})

    with pytest.raises(AnswerNotTakenError):
        await take_stored_question(manager, sid, org, "q_alive")
    assert await traces.latest_pending_decision(sid, org) == {"question_id": "q_alive"}

    # Its replica went silent for longer than a lease: the answer now carries the work on.
    async with manager.session(tenant_org_id=org) as session:
        await session.execute(
            text("UPDATE turn_traces SET heartbeat_at = :then WHERE id = :id"),
            {"then": now - LEASE_TTL_SECONDS - 1, "id": trace_id},
        )
    assert await take_stored_question(manager, sid, org, "q_alive") == {"question_id": "q_alive"}


@pytest.mark.asyncio
async def test_a_tab_on_another_replica_gets_what_the_running_turn_streamed(
    pair: tuple[PostgresEventBus, PostgresEventBus],
) -> None:
    bus_a, bus_b = pair
    _orchestrator(bus_a)
    tab_pod = _orchestrator(bus_b)
    sid = _sid()
    live: RunningTurnLive = {
        "current_reasoning": "Compare the two lock orders.",
        "current_text": "The deadlock comes from",
        "seq": 42,
        "step_ids": ["call_1"],
    }

    async def live_snapshot() -> RunningTurnLive:
        return live

    # Both replicas share this process's registry; a replica never hears its own request, so
    # only the other one answers, as the replica running the turn would.
    _active_running_turns[sid] = {"handlers": SimpleNamespace(live_snapshot=live_snapshot)}
    try:
        relay = tab_pod.cluster_relay
        assert relay is not None
        assert await relay.fetch_running_turn(sid) == live
    finally:
        _active_running_turns.pop(sid, None)


@pytest.mark.asyncio
async def test_a_turn_no_replica_runs_yields_nothing_rather_than_a_wait(
    pair: tuple[PostgresEventBus, PostgresEventBus],
) -> None:
    _, bus_b = pair
    relay = _orchestrator(bus_b).cluster_relay
    assert relay is not None
    assert await relay.fetch_running_turn(_sid()) is None


@pytest.mark.asyncio
async def test_a_decision_nobody_holds_is_still_reported_as_not_found(
    pair: tuple[PostgresEventBus, PostgresEventBus],
    monkeypatch: pytest.MonkeyPatch,
    manager: DatabaseSessionManager,
) -> None:
    await _bind_organization(manager)
    monkeypatch.setattr(cluster, "ACK_TIMEOUT_SECONDS", 0.5)
    _, bus_b = pair
    click_pod = _orchestrator(bus_b)

    with pytest.raises(KeyError):
        await click_pod.submit_human_approval(_sid(), "ap_missing", True)


@pytest.mark.asyncio
async def test_a_gate_belonging_to_another_session_cannot_be_resolved_by_id_alone(
    pair: tuple[PostgresEventBus, PostgresEventBus],
    monkeypatch: pytest.MonkeyPatch,
    manager: DatabaseSessionManager,
) -> None:
    await _bind_organization(manager)
    monkeypatch.setattr(cluster, "ACK_TIMEOUT_SECONDS", 0.5)
    bus_a, bus_b = pair
    turn_pod, click_pod = _orchestrator(bus_a), _orchestrator(bus_b)
    wait = asyncio.Event()
    turn_pod.gates.register_approval(
        "ap_x", "owner_session", wait, ApprovalRequest("ap_x", "deploy", "ship", "high")
    )

    with pytest.raises(KeyError):
        await click_pod.submit_human_approval("someone_elses_session", "ap_x", True)

    assert not wait.is_set()


@pytest.mark.asyncio
async def test_cancelling_on_one_replica_halts_the_turn_running_on_another(
    pair: tuple[PostgresEventBus, PostgresEventBus],
) -> None:
    bus_a, bus_b = pair
    turn_pod, cancel_pod = _orchestrator(bus_a), _orchestrator(bus_b)
    sid = _sid()
    running, stop = asyncio.create_task(asyncio.sleep(60)), TurnStop()
    turn_pod.stops.register(sid, stop)
    stop.cancels(running)
    wait = asyncio.Event()
    turn_pod.gates.register_approval(
        "ap_c", sid, wait, ApprovalRequest("ap_c", "deploy", "ship", "high")
    )

    await cancel_pod.cancel_turn(sid)

    async with asyncio.timeout(3):
        while not running.cancelled():  # noqa: ASYNC110 - waiting for the cluster message
            await asyncio.sleep(0.05)
    assert stop.stopped and wait.is_set()


@pytest.mark.asyncio
@pytest.mark.asyncio
async def test_a_conversation_rewound_on_one_replica_is_read_again_on_another(
    pair: tuple[PostgresEventBus, PostgresEventBus],
) -> None:
    rewinding, other = (_orchestrator(bus) for bus in pair)
    sid = _sid()
    log = InMemoryTranscriptStore()
    rewinding.conversations.transcript_store = log
    other.conversations.transcript_store = log
    await log.append(sid, "org", [ChatMessage(role="user", content=t) for t in ("one", "two")])
    assert len(await other.conversations.of(sid, "org")) == 2

    await log.truncate_to_turn(sid, "org", 1)
    await rewinding.forget_conversation(sid)

    async with asyncio.timeout(5):
        while sid in other.conversations.resident:  # noqa: ASYNC110 - waiting for the cluster message
            await asyncio.sleep(0.02)
    assert [m.content for m in await other.conversations.of(sid, "org")] == ["one"]


async def test_a_replica_does_not_buffer_sessions_it_does_not_serve(
    pair: tuple[PostgresEventBus, PostgresEventBus],
) -> None:
    pod_a, pod_b = pair
    sid = _sid()

    await pod_b.publish(_token(sid, "nobody here is listening"))
    await asyncio.sleep(0.3)

    assert sid not in pod_a._history and pod_a.latest_seq(sid) == 0


async def test_an_approval_is_shown_by_a_replica_that_did_not_serve_its_session(
    pair: tuple[PostgresEventBus, PostgresEventBus],
) -> None:
    pod_a, pod_b = pair
    sid = _sid()
    await pod_b.publish(_token(sid, "before"))
    asked = {"action_id": "ap_1", "action_type": "bash_exec", "command_or_path": "make"}
    asked["risk_level"] = "medium"
    await pod_b.publish(SessionEvent(sid, EventType.APPROVAL_REQUIRED, asked))
    await eventually(lambda: sid in pod_a._history)

    await pod_a.attach(sid)
    history, continuous = pod_a.replay_since(sid, 0)
    assert pending_gates(history).approval == asked
    assert not continuous, "the text before it was not kept here"

    resumed = {"status": "running", "state": "running"}
    await pod_b.publish(SessionEvent(sid, EventType.STATUS_CHANGED, resumed))
    await eventually(lambda: pending_gates(pod_a.replay_since(sid, 0)[0]).approval is None)


# -- one turn per session, cluster-wide -----------------------------------------------------


@pytest.mark.asyncio
async def test_two_replicas_never_run_a_sessions_turns_at_the_same_time() -> None:
    replica_a = ClusterSessionLocks(asyncpg_dsn(TEST_DB_URL), poll_seconds=0.05)
    replica_b = ClusterSessionLocks(asyncpg_dsn(TEST_DB_URL), poll_seconds=0.05)
    sid = _sid()
    running: list[str] = []
    overlap: list[str] = []

    async def turn(locks: ClusterSessionLocks, name: str) -> None:
        async with locks.lock(sid):
            running.append(name)
            if len(running) > 1:
                overlap.append(name)
            await asyncio.sleep(0.3)
            running.remove(name)

    await asyncio.gather(turn(replica_a, "a"), turn(replica_b, "b"), turn(replica_a, "a2"))

    assert overlap == []


@pytest.mark.asyncio
async def test_locks_connect_with_a_url_written_for_the_engine() -> None:
    url = f"{TEST_DB_URL}?ssl=disable&prepared_statement_cache_size=0"
    locks = ClusterSessionLocks(asyncpg_dsn(url), poll_seconds=0.05)

    async with asyncio.timeout(5):
        async with locks.lock(_sid()):
            pass


@pytest.mark.asyncio
async def test_different_sessions_do_not_block_each_other() -> None:
    locks_a = ClusterSessionLocks(asyncpg_dsn(TEST_DB_URL), poll_seconds=0.05)
    locks_b = ClusterSessionLocks(asyncpg_dsn(TEST_DB_URL), poll_seconds=0.05)
    first, second = _sid(), _sid()

    async with locks_a.lock(first):
        async with asyncio.timeout(2):
            async with locks_b.lock(second):
                pass


@pytest.mark.asyncio
async def test_a_replica_that_dies_releases_its_sessions_lock(
    manager: DatabaseSessionManager,
) -> None:
    holder = ClusterSessionLocks(asyncpg_dsn(TEST_DB_URL), poll_seconds=0.05)
    waiter = ClusterSessionLocks(asyncpg_dsn(TEST_DB_URL), poll_seconds=0.05)
    sid = _sid()
    acquired = asyncio.Event()

    async def hold_forever() -> None:
        async with holder.lock(sid):
            acquired.set()
            await asyncio.sleep(60)

    held = asyncio.create_task(hold_forever())
    await asyncio.wait_for(acquired.wait(), 5)
    # A dead replica cannot come back for its lock.
    holder._dsn = "postgresql://majordome_app:majordome_app@127.0.0.1:1/majordome"

    # The holder's database connection is the only thing keeping the lock; kill it.
    await _drop_lock_connection(manager, sid)

    async with asyncio.timeout(10):
        async with waiter.lock(sid):
            pass
    held.cancel()
    with pytest.raises(asyncio.CancelledError):
        await held


@pytest.mark.asyncio
async def test_a_turn_whose_lock_connection_drops_takes_the_lock_back_before_anyone_else(
    manager: DatabaseSessionManager,
) -> None:
    holder = ClusterSessionLocks(asyncpg_dsn(TEST_DB_URL), poll_seconds=0.05)
    waiter = ClusterSessionLocks(
        asyncpg_dsn(TEST_DB_URL), poll_seconds=0.01, retake_grace_seconds=0.5
    )
    sid = _sid()
    order: list[str] = []
    inside, finish = asyncio.Event(), asyncio.Event()

    async def first() -> None:
        async with holder.lock(sid):
            order.append("first in")
            inside.set()
            await finish.wait()
            order.append("first out")

    async def second() -> None:
        async with waiter.lock(sid):
            order.append("second in")

    one = asyncio.create_task(first())
    await asyncio.wait_for(inside.wait(), 5)
    two = asyncio.create_task(second())
    await asyncio.sleep(0.2)
    await _drop_lock_connection(manager, sid)
    await asyncio.sleep(1.5)
    finish.set()
    await asyncio.wait_for(asyncio.gather(one, two), 5)

    assert order == ["first in", "first out", "second in"]


@pytest.mark.asyncio
async def test_a_turn_whose_session_another_replica_took_over_is_told_so(
    manager: DatabaseSessionManager,
) -> None:
    org = await _bind_organization(manager)
    sid = _sid()
    await PostgresSessionStore(manager).create_session(
        SessionRecord(session_id=sid, tenant_org_id=org, tenant_user_id=f"user_{org}", title="t")
    )
    told: list[bool] = []
    locks = ClusterSessionLocks(asyncpg_dsn(TEST_DB_URL), poll_seconds=0.05)
    inside = asyncio.Event()

    async def turn() -> None:
        async with locks.lock(sid):
            try:
                inside.set()
                await asyncio.sleep(60)
            finally:
                told.append(was_taken_over())

    async def reachable_again() -> None:
        await usable.wait()

    usable = asyncio.Event()
    real_connect = locks._connect

    async def connect_once_the_other_is_in() -> Any:
        if inside.is_set():
            await reachable_again()
        return await real_connect()

    locks._connect = connect_once_the_other_is_in  # type: ignore[method-assign]
    running = asyncio.create_task(turn())
    await asyncio.wait_for(inside.wait(), 5)
    other = await asyncpg.connect(asyncpg_dsn(TEST_DB_URL))
    try:
        await _drop_lock_connection(manager, sid)
        # Another replica gets the lock while this one cannot reach the database.
        await other.execute("SELECT pg_advisory_lock(hashtextextended($1, 0))", sid, timeout=5)
        usable.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(running, 5)
    finally:
        await other.close()

    # What the turn then records: ``test_turn_takeover.py``.
    assert told == [True]


@pytest.mark.asyncio
async def test_a_second_instance_on_the_database_leaves_a_running_turn_alone(
    manager: DatabaseSessionManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A rolling update of a single replica, with the in-process bus: the new process neither
    declares the old one's turn dead nor runs that session's next turn beside it."""
    monkeypatch.setenv("DATABASE_URL", TEST_DB_URL)
    monkeypatch.setenv("DEFAULT_SANDBOX_DRIVER", "fake")
    monkeypatch.delenv("MAJORDOME_EVENT_BUS", raising=False)
    org = await _bind_organization(manager)
    sid, trace_id = _sid(), f"trace_{uuid.uuid4().hex[:10]}"
    await PostgresSessionStore(manager).create_session(
        SessionRecord(session_id=sid, tenant_org_id=org, tenant_user_id=f"user_{org}", title="t")
    )
    old = await assemble_core(FastAPI())
    now = int(time.time())
    await TurnTraceStore(manager).begin(
        TurnTraceRecord(
            id=trace_id,
            session_id=sid,
            org_id=org,
            turn_index=1,
            started_at=now,
            ended_at=None,
            status="running",
            owner_instance="the-old-pod",
            heartbeat_at=now,
        )
    )
    async with old.session_locks.lock(sid):
        new = await assemble_core(FastAPI())
        async with new.session_locks.lock_if_free(sid) as free:
            assert not free

    stored = await TurnTraceStore(manager).get(trace_id, org)
    assert stored is not None and stored.status == "running"
    assert new.cluster_dsn and new.shared_bus is None
    for core in (old, new):
        assert core.db_manager is not None
        await core.db_manager.close()
