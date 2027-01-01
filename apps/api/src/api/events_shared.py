"""Event bus shared by every API replica over PostgreSQL ``LISTEN``/``NOTIFY``.

A session's WebSocket can be served by one replica while its turn runs on another. Each
replica keeps the in-process fan-out and replay buffer of :class:`AsyncIOEventBus` and adds
two things: a database-backed per-session sequence (so every replica numbers events
identically) and a broadcast channel carrying published events - and a few control messages
such as "resolve this approval" or "cancel that turn" - to the other replicas.

Sequence numbers are taken and their events announced in one transaction (``event_writer.py``), so
every replica hears a session's events in the order they are numbered. The publishing replica
hands its own events to its clients when it hears them too, in their place among its peers'.

Delivery is at-most-once, like the in-process bus: a replica that is disconnected from the
database misses events, and clients recover through the existing resume/snapshot protocol.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import time
import uuid
from collections.abc import Awaitable, Callable
from typing import Any

import asyncpg
from sqlalchemy import make_url, text
from sqlalchemy.ext.asyncio import AsyncSession

from api.db.session import DatabaseSessionManager
from api.event_writer import Announcement, EventWriter, number
from api.events import AsyncIOEventBus
from api.services.metrics import record_broadcast_failure
from api.services.pending_gates import asks_a_person
from specifications.interfaces.events import EventType, SessionEvent

logger = logging.getLogger(__name__)

CHANNEL = "majordome_events"
# A NOTIFY payload must be under 8000 bytes. The envelope is ASCII JSON and putting a part of it
# into a frame escapes its quotes and backslashes again, which at most doubles it.
MAX_CHUNK_CHARS = 3800
# Above this a message is not broadcast: peers see a gap and resync from the stored session.
MAX_BROADCAST_CHARS = 8_000_000
CHUNK_REASSEMBLY_TTL_SECONDS = 30.0
RECONNECT_DELAY_SECONDS = 2.0
# How long a publisher waits to hear its own event before delivering it out of turn.
ECHO_TIMEOUT_SECONDS = 2.0
CONNECT_TIMEOUT_SECONDS = 10.0
# A peer that vanishes without closing the connection raises nothing: the listener is asked.
HEARTBEAT_SECONDS = 5.0
HEARTBEAT_TIMEOUT_SECONDS = 5.0
# Read by SQLAlchemy's asyncpg dialect itself; asyncpg does not take them.
_ENGINE_ONLY_ARGUMENTS = (
    "prepared_statement_cache_size",
    "prepared_statement_name_func",
    "async_fallback",
    "async_creator_fn",
)

ControlHandler = Callable[[dict[str, Any]], Awaitable[None]]


def encode_event(event: SessionEvent) -> str:
    return json.dumps(
        {
            "session_id": event.session_id,
            "event_type": event.event_type.value,
            "payload": event.payload,
            "timestamp_ms": event.timestamp_ms,
            "seq": event.seq,
        },
        default=str,
    )


def decode_event(document: str) -> SessionEvent:
    data = json.loads(document)
    return SessionEvent(
        session_id=data["session_id"],
        event_type=EventType(data["event_type"]),
        payload=data["payload"],
        timestamp_ms=data["timestamp_ms"],
        seq=data["seq"],
    )


def asyncpg_dsn(sqlalchemy_url: str) -> str:
    """A SQLAlchemy URL without its driver, as :func:`connect_postgres` is given it."""
    return sqlalchemy_url.replace("postgresql+asyncpg://", "postgresql://", 1)


async def connect_postgres(url: str) -> asyncpg.Connection:
    """A raw connection made with the arguments the application's engine would use.

    asyncpg reads a URL differently from SQLAlchemy: ``ssl=`` would reach the server as a
    setting it refuses, and a ``#`` left bare in the password would cut the URL short.
    """
    parsed = make_url(url).set(drivername="postgresql+asyncpg")
    _, arguments = parsed.get_dialect()().create_connect_args(parsed)
    for name in _ENGINE_ONLY_ARGUMENTS:
        arguments.pop(name, None)
    connection: asyncpg.Connection = await asyncpg.connect(
        **{**arguments, "timeout": CONNECT_TIMEOUT_SECONDS}
    )
    return connection


class PostgresEventBus(AsyncIOEventBus):
    """``AsyncIOEventBus`` whose events and control messages reach every replica."""

    def __init__(
        self,
        manager: DatabaseSessionManager,
        listen_dsn: str,
        *,
        instance_id: str | None = None,
        history_size: int = 2000,
    ) -> None:
        super().__init__(history_size=history_size)
        self._manager = manager
        self._listen_dsn = listen_dsn
        self.instance_id = instance_id or uuid.uuid4().hex
        self._control_handlers: dict[str, ControlHandler] = {}
        self._chunks: dict[str, tuple[float, dict[int, str]]] = {}
        self._listener: asyncpg.Connection | None = None
        self._supervisor: asyncio.Task[None] | None = None
        self._consumer: asyncio.Task[None] | None = None
        self._inbox: asyncio.Queue[str] = asyncio.Queue()
        self._listening = asyncio.Event()
        self._dropped = asyncio.Event()
        self._suspect = asyncio.Event()
        self._tasks: set[asyncio.Task[None]] = set()
        # This replica's events announced but not heard back yet, by message id.
        self._unheard: dict[str, Announcement] = {}
        self._writer = EventWriter(self._write_batch, self._broadcast_failed)

    # -- lifecycle -----------------------------------------------------------------------

    async def start(self) -> None:
        """Begin listening; returns once the first subscription is active."""
        self._consumer = asyncio.create_task(self._consume())
        self._supervisor = asyncio.create_task(self._supervise())
        await asyncio.wait_for(self._listening.wait(), timeout=10)

    async def close(self) -> None:
        if self._supervisor is not None:
            self._supervisor.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._supervisor
            self._supervisor = None
        await self._drop_listener()
        if self._consumer is not None:
            self._consumer.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._consumer
            self._consumer = None

    async def _supervise(self) -> None:
        """Keep one LISTEN connection alive, reconnecting if it drops."""
        while True:
            try:
                self._dropped = asyncio.Event()
                self._listener = await connect_postgres(self._listen_dsn)
                self._listener.add_termination_listener(self._on_listener_closed)
                await self._listener.add_listener(CHANNEL, self._on_notification)
                self._listening.set()
                await self._watch(self._listener)
                logger.warning("Event bus listener connection closed; reconnecting.")
            except asyncio.CancelledError:
                raise
            except Exception as err:
                logger.warning("Event bus listener failed (%s); retrying.", err)
            finally:
                await self._drop_listener()
            await asyncio.sleep(RECONNECT_DELAY_SECONDS)

    async def _watch(self, listener: asyncpg.Connection) -> None:
        """Return once the listener is closed; raise once it no longer answers."""
        while True:
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._suspect.wait(), HEARTBEAT_SECONDS)
            self._suspect.clear()
            if self._dropped.is_set():
                return
            try:
                await listener.execute("SELECT 1", timeout=HEARTBEAT_TIMEOUT_SECONDS)
            except Exception:
                listener.terminate()  # closing it politely would wait on the same silence
                raise
            self._listening.set()

    def _on_listener_closed(self, _connection: object) -> None:
        self._dropped.set()
        self._suspect.set()

    async def _drop_listener(self) -> None:
        listener, self._listener = self._listener, None
        self._listening.clear()
        for one in self._unheard.values():
            if not one.heard.done():
                one.heard.set_result(None)  # nothing more will be heard: deliver directly
        if listener is not None and not listener.is_closed():
            with contextlib.suppress(Exception):
                await listener.close(timeout=2)

    # -- publishing ----------------------------------------------------------------------

    async def attach(self, session_id: str) -> None:
        """Adopt the shared sequence for a session this replica is about to serve."""
        # Interested first: a peer's event published while the counter is read is buffered too.
        self._history.open(session_id)
        shared = await self._read_counter(session_id)
        async with self._lock:
            if shared > self._last_seq.get(session_id, 0):
                self._last_seq[session_id] = shared

    async def publish(self, event: SessionEvent) -> None:
        announcement = Announcement(event, uuid.uuid4().hex[:12])
        numbered = await self._writer.send(announcement)
        if numbered and announcement.announced and self._listening.is_set():
            try:
                await asyncio.wait_for(asyncio.shield(announcement.heard), ECHO_TIMEOUT_SECONDS)
            except TimeoutError:
                # Nothing waits for an echo again until the listener has answered.
                self._listening.clear()
                self._suspect.set()
        unheard = self._unheard.pop(announcement.message_id, None)
        if announcement.announced and unheard is None:
            return  # Heard, and delivered in its place among the peers' events.
        if not numbered:
            # Streaming must survive a database blip; the local counter keeps this replica's
            # clients coherent and the resume protocol heals any cross-replica divergence.
            event.seq = self._last_seq.get(event.session_id, 0) + 1
            self._last_seq[event.session_id] = event.seq
        await self._deliver_locally(event)

    async def _write_batch(self, batch: list[Announcement]) -> None:
        frames: list[str] = []
        async with self._manager.session() as session:
            sessions = {one.event.session_id for one in batch}
            await number(session, batch, {sid: self._last_seq.get(sid, 0) for sid in sessions})
            for one in batch:
                try:
                    message = {"k": "event", "d": encode_event(one.event)}
                    parts = self._frames(message, one.message_id)
                except (TypeError, ValueError) as err:
                    self._broadcast_failed(err)  # This one alone: the others still go.
                    continue
                if parts:
                    frames += parts
                    # Before the commit: the notification can arrive before the commit returns.
                    one.announced = True
                    self._unheard[one.message_id] = one
            await self._notify(session, frames)

    async def _read_counter(self, session_id: str) -> int:
        try:
            async with self._manager.session() as session:
                value = await session.scalar(
                    text("SELECT last_seq FROM session_event_counters WHERE session_id = :sid"),
                    {"sid": session_id},
                )
            return int(value or 0)
        except Exception as err:
            logger.warning("Could not read the shared event sequence: %s", err)
            return 0

    async def _deliver_locally(self, event: SessionEvent) -> None:
        async with self._lock:
            self._last_seq[event.session_id] = max(
                self._last_seq.get(event.session_id, 0), event.seq
            )
            self._history.add(event)
            queues = list(self._subscribers.get(event.session_id, set()))
        for queue in queues:
            queue.offer(event)

    def evict(self, session_id: str) -> None:
        super().evict(session_id)
        with contextlib.suppress(RuntimeError):
            task = asyncio.get_running_loop().create_task(self._delete_counter(session_id))
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)

    async def _delete_counter(self, session_id: str) -> None:
        try:
            async with self._manager.session() as session:
                await session.execute(
                    text("DELETE FROM session_event_counters WHERE session_id = :sid"),
                    {"sid": session_id},
                )
        except Exception as err:
            logger.debug("Could not drop the shared event counter: %s", err)

    # -- control messages ----------------------------------------------------------------

    @property
    def database(self) -> DatabaseSessionManager:
        return self._manager

    def on_control(self, kind: str, handler: ControlHandler) -> None:
        """Run ``handler`` for control messages of ``kind`` sent by any replica."""
        self._control_handlers[kind] = handler

    async def publish_control(self, kind: str, body: dict[str, Any]) -> None:
        """Send a control message to every *other* replica."""
        await self._broadcast({"k": "control", "t": kind, "d": json.dumps(body, default=str)})

    # -- transport -----------------------------------------------------------------------

    async def _broadcast(self, message: dict[str, Any]) -> None:
        try:
            frames = self._frames(message, uuid.uuid4().hex[:12])
            async with self._manager.session() as session:
                await self._notify(session, frames)
        except Exception as err:
            self._broadcast_failed(err)

    def _broadcast_failed(self, err: Exception) -> None:
        record_broadcast_failure()
        logger.warning("Could not broadcast to other replicas: %s", err)

    def _frames(self, message: dict[str, Any], message_id: str) -> list[str]:
        """The notifications that carry ``message``; none when it is too large to be sent."""
        envelope = json.dumps({**message, "o": self.instance_id}, default=str)
        if len(envelope) > MAX_BROADCAST_CHARS:
            record_broadcast_failure()
            logger.warning("Not broadcasting a message of %d characters", len(envelope))
            return []
        parts = [
            envelope[i : i + MAX_CHUNK_CHARS] for i in range(0, len(envelope), MAX_CHUNK_CHARS)
        ]
        return [
            json.dumps({"m": message_id, "i": index, "n": len(parts), "p": part})
            for index, part in enumerate(parts)
        ]

    async def _notify(self, session: AsyncSession, frames: list[str]) -> None:
        """Announce ``frames``, in their order, when ``session`` commits."""
        if frames:
            await session.execute(
                text(
                    "SELECT count(pg_notify(:channel, frame)) FROM "
                    "unnest(CAST(:frames AS text[])) AS sent(frame)"
                ),
                {"channel": CHANNEL, "frames": frames},
            )

    def _on_notification(
        self, _connection: object, _pid: int, _channel: str, payload: object
    ) -> None:
        self._inbox.put_nowait(str(payload))

    async def _consume(self) -> None:
        """Handle notifications one at a time, so events keep the order they arrived in."""
        while True:
            await self._handle_frame(await self._inbox.get())

    async def _handle_frame(self, payload: str) -> None:
        try:
            frame = json.loads(payload)
            envelope = self._reassemble(frame)
            if envelope is None:
                return
            if envelope.get("o") == self.instance_id:
                await self._heard_own(str(frame["m"]))
                return
            if envelope["k"] == "event":
                event = decode_event(envelope["d"])
                # Every replica hears every event; only buffer sessions this one serves, or
                # each replica would hold the whole cluster's streams in memory. What a person is
                # asked is kept by all: the answer may be given through any of them.
                if (
                    event.session_id in self._subscribers
                    or event.session_id in self._history
                    or asks_a_person(event)
                ):
                    await self._deliver_locally(event)
            elif envelope["k"] == "control":
                handler = self._control_handlers.get(envelope["t"])
                if handler is not None:
                    self._run_control(handler, json.loads(envelope["d"]))
        except Exception:
            logger.exception("Dropped a malformed cluster message")

    async def _heard_own(self, message_id: str) -> None:
        unheard = self._unheard.pop(message_id, None)
        if unheard is None:
            return
        await self._deliver_locally(unheard.event)
        if not unheard.heard.done():
            unheard.heard.set_result(None)

    def _run_control(self, handler: ControlHandler, body: dict[str, Any]) -> None:
        """A handler may wait on the database or a turn: it must not hold up the stream."""

        async def run() -> None:
            try:
                await handler(body)
            except Exception:
                logger.exception("A cluster control message failed")

        task = asyncio.create_task(run())
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    def _reassemble(self, frame: dict[str, Any]) -> dict[str, Any] | None:
        now = time.monotonic()
        for stale in [
            m for m, (seen, _) in self._chunks.items() if now - seen > CHUNK_REASSEMBLY_TTL_SECONDS
        ]:
            del self._chunks[stale]
        if frame["n"] == 1:
            return dict(json.loads(frame["p"]))
        _, parts = self._chunks.setdefault(frame["m"], (now, {}))
        parts[frame["i"]] = frame["p"]
        if len(parts) < frame["n"]:
            return None
        del self._chunks[frame["m"]]
        return dict(json.loads("".join(parts[i] for i in range(frame["n"]))))
