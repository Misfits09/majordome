"""The connect snapshot loses nothing, however slow the session read is."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import api.sockets.session_socket as module
import pytest
from api.events import AsyncIOEventBus
from api.sockets.session_socket import SessionSocket

from specifications.interfaces.events import EventType, SessionEvent

SESSION_ID = "session_x"


def _status(status: str, *, final: bool | None = None) -> SessionEvent:
    """A status event; terminal statuses are the runner's closing event unless said otherwise."""
    is_final = status != "running" if final is None else final
    payload: dict[str, object] = {"status": status}
    if is_final:
        payload["final"] = True
    return SessionEvent(session_id=SESSION_ID, event_type=EventType.STATUS_CHANGED, payload=payload)


def _token(delta: str) -> SessionEvent:
    return SessionEvent(session_id=SESSION_ID, event_type=EventType.TOKEN, payload={"delta": delta})


def _socket(bus: AsyncIOEventBus, store: Any) -> SessionSocket:
    socket = SessionSocket.__new__(SessionSocket)
    socket._session_id = SESSION_ID
    socket._event_bus = bus
    socket._store = store
    socket._db = None
    socket._stored_decision = None
    socket._session = SimpleNamespace(session_id=SESSION_ID, metadata={})
    socket._is_answer_recorded = False
    return socket


@pytest.fixture(autouse=True)
def _plain_session_dump(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(module, "asdict", lambda value: {"session_id": value.session_id})


def test_snapshot_is_synchronous() -> None:
    assert not asyncio.iscoroutinefunction(SessionSocket._snapshot)


@pytest.mark.asyncio
async def test_a_turn_in_flight_is_replayed_from_its_start() -> None:
    bus = AsyncIOEventBus()
    for event in (_status("completed"), _status("running"), _token("Hel"), _token("lo")):
        await bus.publish(event)
    frame, floor = _socket(bus, None)._snapshot(seq_before_read=bus.latest_seq(SESSION_ID))
    assert floor == 4
    assert frame["catch_up"]["from_seq"] == 1
    assert [e["payload"].get("delta") for e in frame["catch_up"]["events"]] == [None, "Hel", "lo"]


@pytest.mark.asyncio
async def test_repeated_running_statuses_do_not_move_the_start_of_the_turn() -> None:
    bus = AsyncIOEventBus()
    for event in (
        _status("completed"),
        _status("running"),
        _token("first "),
        _status("running"),
        _token("second"),
    ):
        await bus.publish(event)
    frame, _ = _socket(bus, None)._snapshot(seq_before_read=bus.latest_seq(SESSION_ID))
    deltas = [e["payload"].get("delta") for e in frame["catch_up"]["events"]]
    assert deltas == [None, "first ", None, "second"]


@pytest.mark.asyncio
async def test_an_idle_session_needs_no_catch_up() -> None:
    bus = AsyncIOEventBus()
    for event in (_status("running"), _token("done"), _status("completed")):
        await bus.publish(event)
    frame, _ = _socket(bus, None)._snapshot(seq_before_read=bus.latest_seq(SESSION_ID))
    assert frame["catch_up"] is None


@pytest.mark.asyncio
async def test_a_turn_finishing_during_the_slow_session_read_is_not_lost() -> None:
    bus = AsyncIOEventBus()
    await bus.publish(_status("completed"))

    async def slow_get_session(session_id: str) -> Any:
        # The turn runs to completion while the record is being read: the record read
        # started before its answer was stored.
        for event in (_status("running"), _token("answer"), _status("completed")):
            await bus.publish(event)
        await asyncio.sleep(0.01)
        return SimpleNamespace(session_id=session_id, metadata={})

    socket = _socket(bus, SimpleNamespace(get_session=slow_get_session))
    queue, close = bus.open_queue(SESSION_ID)
    seq_before_read = bus.latest_seq(SESSION_ID)
    await socket._load_baseline()
    frame, floor = socket._snapshot(seq_before_read)
    close()

    deltas = [e["payload"].get("delta") for e in frame["catch_up"]["events"]]
    assert "answer" in deltas
    assert frame["catch_up"]["from_seq"] == seq_before_read
    assert frame["catch_up"]["record_seq"] == seq_before_read
    assert floor == bus.latest_seq(SESSION_ID)
    assert queue.qsize() == 3


@pytest.mark.asyncio
async def test_the_live_stream_skips_what_the_snapshot_already_carried() -> None:
    bus = AsyncIOEventBus()
    queue, close = bus.open_queue(SESSION_ID)
    for event in (_token("old"), _token("new")):
        await bus.publish(event)
    sent: list[dict[str, Any]] = []
    delivered = asyncio.Event()

    async def send_json(frame: dict[str, Any]) -> None:
        sent.append(frame)
        delivered.set()

    socket = _socket(bus, None)
    socket._ws = SimpleNamespace(send_json=send_json)  # type: ignore[assignment]
    task = asyncio.create_task(socket._stream_events(queue, floor_seq=1))
    await asyncio.wait_for(delivered.wait(), timeout=1)
    task.cancel()
    close()
    assert [f["payload"]["delta"] for f in sent] == ["new"]


@pytest.mark.asyncio
async def test_the_orchestrators_completion_does_not_end_the_turn_before_the_answer_is_stored() -> (
    None
):
    bus = AsyncIOEventBus()
    for event in (
        _status("running"),
        _token("answer"),
        # The orchestrator reports completion first; the runner stores the answer and only
        # then publishes its own closing event.
        SessionEvent(
            session_id=SESSION_ID,
            event_type=EventType.STATUS_CHANGED,
            payload={"state": "completed", "status": "completed", "message": "Turn complete."},
        ),
    ):
        await bus.publish(event)
    frame, _ = _socket(bus, None)._snapshot(seq_before_read=bus.latest_seq(SESSION_ID))
    deltas = [e["payload"].get("delta") for e in frame["catch_up"]["events"]]
    assert "answer" in deltas, "the tokens must reach a client that connects at this moment"

    await bus.publish(_status("completed"))
    after, _ = _socket(bus, None)._snapshot(seq_before_read=bus.latest_seq(SESSION_ID))
    assert after["catch_up"] is None, "once the runner closed the turn the record is complete"


@pytest.mark.parametrize("since", ["nothing", "another turn"])
async def test_a_record_read_before_it_says_the_turn_ended_does_not_revive_it(
    since: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A turn publishes its closing event, then marks its record idle. A page that connected in
    between was told a turn was running, after the only event that says it ended: it showed
    "Working" until it was reloaded."""
    monkeypatch.setattr(
        module, "asdict", lambda value: {"session_id": value.session_id, "is_processing": True}
    )
    bus = AsyncIOEventBus()
    for event in (_status("running"), _token("answer"), _status("completed")):
        await bus.publish(event)
    if since == "another turn":
        await bus.publish(_status("running"))
    socket = _socket(bus, None)
    socket._running_turn = {"status": "running", "turn_index": 1}

    frame, _ = socket._snapshot(seq_before_read=bus.latest_seq(SESSION_ID))

    running = since == "another turn"
    assert frame["session"]["is_processing"] is running
    assert (frame["running_turn"] is not None) is running


async def test_a_turn_that_ends_after_the_read_began_is_closed_by_its_own_event(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        module, "asdict", lambda value: {"session_id": value.session_id, "is_processing": True}
    )
    bus = AsyncIOEventBus()
    for event in (_status("running"), _token("answer")):
        await bus.publish(event)
    seq_before_read = bus.latest_seq(SESSION_ID)
    await bus.publish(_status("completed"))
    socket = _socket(bus, None)
    socket._running_turn = {"status": "running", "turn_index": 1}

    frame, _ = socket._snapshot(seq_before_read)

    # The record may predate the stored answer: the page replays the turn's end instead.
    assert frame["session"]["is_processing"] is True
    assert frame["catch_up"]["events"][-1]["payload"].get("final") is True


@pytest.mark.asyncio
async def test_a_turn_that_ended_waiting_is_not_sent_again_to_each_connection() -> None:
    bus = AsyncIOEventBus()
    for event in (_status("running"), _token("Waiting on CI."), _status("waiting")):
        await bus.publish(event)

    frame, _ = _socket(bus, None)._snapshot(seq_before_read=bus.latest_seq(SESSION_ID))

    assert frame["catch_up"] is None


class _SlowClient:
    """A WebSocket whose sends block until the client reads again."""

    def __init__(self) -> None:
        self.reading = asyncio.Event()
        self.sent: list[int] = []
        self.closed_with: int | None = None
        self.application_state = None

    async def send_json(self, frame: dict[str, Any]) -> None:
        await self.reading.wait()
        self.sent.append(frame["seq"])

    async def close(self, code: int, reason: str = "") -> None:
        self.closed_with = code


@pytest.mark.asyncio
async def test_a_client_that_falls_behind_is_disconnected_so_it_resumes_without_a_gap() -> None:
    bus = AsyncIOEventBus()
    socket = _socket(bus, None)
    socket._ws = client = _SlowClient()  # type: ignore[assignment]
    queue, close = bus.open_queue(SESSION_ID)
    stream = asyncio.create_task(socket._stream_events(queue, 0))
    try:
        for n in range(599):
            await bus.publish(_token(str(n)))
        await bus.publish(_status("completed"))
        client.reading.set()
        await asyncio.wait_for(stream, 2)
    finally:
        close()

    assert client.closed_with == 1013
    resumed, continuous = bus.replay_since(SESSION_ID, max(client.sent, default=0))
    assert continuous
    assert client.sent + [event.seq for event in resumed] == list(range(1, 601))


@pytest.mark.parametrize("since", ["nothing", "its end", "another turn"])
async def test_an_answer_the_record_holds_is_not_sent_again(since: str) -> None:
    """A turn stores its answer, then publishes its closing event. A page that connected in
    between showed the answer twice: from the record, and from the events."""

    def begins(turn_id: str) -> SessionEvent:
        started = _status("running")
        started.payload.update(turn_start=True, turn_id=turn_id)
        return started

    bus = AsyncIOEventBus()
    queue, close = bus.open_queue(SESSION_ID)
    for event in (begins("t1"), _token("stored")):
        await bus.publish(event)
    seq_before_read = bus.latest_seq(SESSION_ID)
    if since != "nothing":
        await bus.publish(_status("completed"))
    if since == "another turn":
        for event in (begins("t2"), _token("next")):
            await bus.publish(event)
    sent: list[dict[str, Any]] = []

    async def send_json(frame: dict[str, Any]) -> None:
        sent.append(frame)

    socket = _socket(bus, None)
    socket._ws = SimpleNamespace(send_json=send_json)  # type: ignore[assignment]
    socket._session.metadata = {"current_turn": {"id": "t1", "ended": "completed"}}
    socket._running_turn = {"status": "running", "current_text": "of the turn now running"}

    frame, floor = socket._snapshot(seq_before_read)
    # What another replica streamed reaches this one late, then the turn's end and the next turn.
    streaming = asyncio.create_task(socket._stream_events(queue, floor))
    late = [_token("stored, late")] if since == "nothing" else []
    for event in (*late, _status("completed"), begins("t3"), _token("live")):
        await bus.publish(event)
    await asyncio.sleep(0.05)
    streaming.cancel()
    close()

    replayed = frame["catch_up"]["events"] if frame["catch_up"] else []
    shown = [e["payload"].get("delta") for e in (*replayed, *sent) if e["event_type"] == "token"]
    assert shown == (["next", "live"] if since == "another turn" else ["live"])
    assert (frame["running_turn"] is not None) is (since == "another turn")
