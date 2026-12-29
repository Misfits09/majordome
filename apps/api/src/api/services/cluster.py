"""Cross-replica delivery of decisions to, and reads of, the replica running a turn.

An approval click, an answer to a question or a cancel can land on any API replica, while the
turn that is waiting for it runs on exactly one. The receiving replica asks its peers over the
shared event bus; the replica holding the gate resolves it and acknowledges, so the user's
request still fails with "not found" when no replica has the gate (a stale or invented id).
A tab connecting to another replica mid-turn asks the same way for what the turn has streamed
since its last stored step.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import re
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Coroutine
from contextlib import asynccontextmanager
from typing import Any

import asyncpg
from agent_core.orchestrator import AsyncReActOrchestrator

from api.db.session import current_tenant_org_id
from api.events_shared import PostgresEventBus, connect_postgres
from api.services.metrics import DEFAULT_SESSION_LOCK_CAPACITY, SessionWriteLocks
from api.services.relayed_decisions import RelayedDecisions
from api.services.shutdown import mark_taken_over
from api.turns.running import live_part
from specifications.interfaces.agent import AnswerNotTakenError, RunningTurnLive

logger = logging.getLogger(__name__)

ACK_TIMEOUT_SECONDS = 2.0
# A tab opening a conversation waits this long at most for the replica running its turn.
RUNNING_TURN_TIMEOUT_SECONDS = 1.5


class ClusterRelay:
    """``ClusterRelayProtocol`` over the shared event bus."""

    def __init__(self, bus: PostgresEventBus, orchestrator: AsyncReActOrchestrator) -> None:
        self._bus = bus
        self._orchestrator = orchestrator
        self._decisions = RelayedDecisions(bus.database)
        self._pending: dict[str, asyncio.Future[bool]] = {}
        self._running_replies: dict[str, asyncio.Future[RunningTurnLive]] = {}
        bus.on_control("gate", self._on_gate_request)
        bus.on_control("gate_ack", self._on_gate_ack)
        bus.on_control("cancel", self._on_cancel)
        bus.on_control("cancel_subagents", self._on_cancel_subagents)
        bus.on_control("forget", self._on_forget)
        bus.on_control("running_turn", self._on_running_turn_request)
        bus.on_control("running_turn_reply", self._on_running_turn_reply)

    # -- outbound ------------------------------------------------------------------------

    async def forward_approval(self, session_id: str, action_id: str, approved: bool) -> bool:
        return await self._hand_over(
            {"gate": "approval", "session_id": session_id, "id": action_id, "approved": approved}
        )

    async def forward_question(
        self,
        session_id: str,
        question_id: str,
        selected_options: list[str],
        custom_text: str | None,
        by_other: bool = False,
    ) -> bool:
        return await self._hand_over(
            {
                "by_other": by_other,
                "gate": "question",
                "session_id": session_id,
                "id": question_id,
                "selected_options": selected_options,
                "custom_text": custom_text,
            }
        )

    async def broadcast_cancel(self, session_id: str) -> None:
        await self._bus.publish_control("cancel", {"session_id": session_id})

    async def broadcast_cancel_subagents(self, session_id: str) -> None:
        await self._bus.publish_control("cancel_subagents", {"session_id": session_id})

    async def broadcast_forget(self, session_id: str) -> None:
        await self._bus.publish_control("forget", {"session_id": session_id})

    async def fetch_running_turn(self, session_id: str) -> RunningTurnLive | None:
        request_id = uuid.uuid4().hex
        reply: asyncio.Future[RunningTurnLive] = asyncio.get_running_loop().create_future()
        self._running_replies[request_id] = reply
        try:
            await self._bus.publish_control(
                "running_turn", {"session_id": session_id, "request_id": request_id}
            )
            return await asyncio.wait_for(reply, timeout=RUNNING_TURN_TIMEOUT_SECONDS)
        except TimeoutError:
            return None
        finally:
            self._running_replies.pop(request_id, None)

    async def _hand_over(self, decision: dict[str, Any]) -> bool:
        """Offer a decision to the other replicas; True only when one of them acts on it."""
        org_id = current_tenant_org_id.get()
        if not org_id:
            logger.warning("No organization bound: not relaying a decision")
            return False
        try:
            relay_id = await self._decisions.put(org_id, decision)
        except AnswerNotTakenError:
            raise
        except Exception as err:
            logger.warning("Could not relay a decision: %s", err)
            return False
        waiter: asyncio.Future[bool] = asyncio.get_running_loop().create_future()
        self._pending[relay_id] = waiter
        try:
            await self._bus.publish_control("gate", {"relay_id": relay_id, "org_id": org_id})
            with contextlib.suppress(TimeoutError):
                return await asyncio.wait_for(asyncio.shield(waiter), timeout=ACK_TIMEOUT_SECONDS)
            # No word yet: taking the decision back settles whether it will ever be acted on.
            try:
                return not await self._decisions.withdraw(org_id, relay_id)
            except Exception as err:
                logger.warning("Could not withdraw a relayed decision: %s", err)
                return False
        finally:
            self._pending.pop(relay_id, None)

    # -- inbound -------------------------------------------------------------------------

    async def _on_gate_request(self, body: dict[str, Any]) -> None:
        # Resolve against local state only: re-forwarding would bounce the request around.
        try:
            taken = await self._decisions.take(
                str(body["org_id"]), str(body["relay_id"]), self._decide
            )
        except KeyError:
            return  # not ours; the replica that holds the gate answers
        if taken:
            await self._bus.publish_control("gate_ack", {"relay_id": body["relay_id"]})

    def _decide(self, decision: dict[str, Any]) -> None:
        gates = self._orchestrator.gates
        if decision["gate"] == "approval":
            gates.submit_human_approval(
                decision["session_id"], decision["id"], bool(decision["approved"])
            )
        else:
            gates.submit_question_answer(
                decision["session_id"],
                decision["id"],
                list(decision.get("selected_options") or []),
                decision.get("custom_text"),
                bool(decision.get("by_other")),
            )

    async def _on_gate_ack(self, body: dict[str, Any]) -> None:
        waiter = self._pending.get(body["relay_id"])
        if waiter is not None and not waiter.done():
            waiter.set_result(True)

    async def _on_cancel(self, body: dict[str, Any]) -> None:
        await self._orchestrator.cancel_turn(body["session_id"], propagate=False)

    async def _on_cancel_subagents(self, body: dict[str, Any]) -> None:
        await self._orchestrator.subagent_runner.cancel_session(body["session_id"])

    async def _on_forget(self, body: dict[str, Any]) -> None:
        await self._orchestrator.forget_conversation(body["session_id"], propagate=False)

    async def _on_running_turn_request(self, body: dict[str, Any]) -> None:
        live = await live_part(str(body["session_id"]))
        if live is None:
            return  # not running here; the replica that runs it answers
        await self._bus.publish_control(
            "running_turn_reply", {"request_id": body["request_id"], "live": live}
        )

    async def _on_running_turn_reply(self, body: dict[str, Any]) -> None:
        reply = self._running_replies.get(body["request_id"])
        if reply is not None and not reply.done():
            reply.set_result(_running_turn_live(body["live"]))


def _running_turn_live(raw: dict[str, Any]) -> RunningTurnLive:
    return {
        "current_reasoning": str(raw.get("current_reasoning") or ""),
        "current_text": str(raw.get("current_text") or ""),
        "seq": int(raw.get("seq") or 0),
        "step_ids": [str(step_id) for step_id in raw.get("step_ids") or []],
    }


_DATABASE_ERRORS = (OSError, asyncpg.PostgresError, asyncpg.InterfaceError, TimeoutError)
# Which server process holds it is read in the same round trip: a waiter's hold must be brief.
_TRY_LOCK = (
    "SELECT pg_try_advisory_lock(hashtextextended($1, 0)) AS locked, pid, backend_start "
    "FROM pg_stat_activity WHERE pid = pg_backend_pid()"
)
_UNLOCK = "SELECT pg_advisory_unlock(hashtextextended($1, 0))"
_RETAKE_ATTEMPTS = 3


class _SessionHold:
    """One session's advisory lock, on a connection of its own."""

    def __init__(
        self, connect: Callable[[], Awaitable[asyncpg.Connection]], session_id: str
    ) -> None:
        self._connect = connect
        self.session_id = session_id
        self.connection: asyncpg.Connection | None = None
        self._backend: tuple[int, Any] | None = None

    async def open(self) -> asyncpg.Connection:
        if self.connection is None or self.connection.is_closed():
            self.connection = await self._connect()
        return self.connection

    async def try_lock(self) -> bool:
        connection = await self.open()
        row = await connection.fetchrow(_TRY_LOCK, self.session_id, timeout=10)
        if row is None or not row["locked"]:
            return False
        self._backend = (row["pid"], row["backend_start"])
        return True

    async def unlock(self) -> None:
        if self.connection is not None and not self.connection.is_closed():
            with contextlib.suppress(*_DATABASE_ERRORS):
                await self.connection.fetchval(_UNLOCK, self.session_id, timeout=10)

    def drop(self) -> None:
        if self.connection is not None:
            self.connection.terminate()
            self.connection = None

    async def close(self) -> None:
        connection, self.connection = self.connection, None
        if connection is not None:
            with contextlib.suppress(Exception):
                await connection.close(timeout=2)

    async def end_lost_backend(self) -> None:
        """A connection given up on here may still be open at the server, holding the lock."""
        if self._backend is None:
            return
        connection = await self.open()
        await connection.execute(
            "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
            "WHERE pid = $1 AND backend_start = $2",
            *self._backend,
            timeout=10,
        )


class ClusterSessionLocks(SessionWriteLocks):
    """Single-writer-per-session across every API process.

    The in-process lock still queues local contenders, so at most one task per process ever
    contends in the database. The cluster lock is a PostgreSQL session-level advisory lock
    held on a dedicated connection for the life of the turn: if the process dies, the
    connection drops and the lock is released with it.

    The connection can also drop under a live holder (a database failover). The holder notices
    and takes the lock again; when another process has it by then, the holder is cancelled. A
    process that had to wait leaves a freed lock alone for a moment, so that a live holder gets
    there first.
    """

    def __init__(
        self,
        dsn: str,
        capacity: int = DEFAULT_SESSION_LOCK_CAPACITY,
        poll_seconds: float = 0.25,
        *,
        heartbeat_seconds: float = 5.0,
        retake_grace_seconds: float = 1.0,
    ) -> None:
        super().__init__(capacity)
        self._dsn = dsn
        self._poll_seconds = poll_seconds
        self._heartbeat_seconds = heartbeat_seconds
        self._retake_grace_seconds = retake_grace_seconds

    @asynccontextmanager
    async def lock(self, session_id: str) -> AsyncIterator[None]:
        async with super().lock(session_id):
            async with self._hold_cluster_lock(session_id):
                yield

    @asynccontextmanager
    async def lock_if_free(self, session_id: str) -> AsyncIterator[bool]:
        async with super().lock_if_free(session_id) as free_here:
            if not free_here:
                yield False
                return
            async with self._hold_cluster_lock(session_id, wait=False) as acquired:
                yield acquired

    @asynccontextmanager
    async def _hold_cluster_lock(self, session_id: str, wait: bool = True) -> AsyncIterator[bool]:
        hold = _SessionHold(self._connect, session_id)
        guard: asyncio.Task[None] | None = None
        acquired = False
        try:
            await hold.open()
            acquired = await self._acquire(hold, wait)
            if acquired:
                holder = asyncio.current_task()
                assert holder is not None
                guard = asyncio.create_task(self._guard(hold, holder))
            yield acquired
        finally:
            if guard is not None:
                guard.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await guard
            if acquired:
                await hold.unlock()
            await hold.close()

    async def _connect(self) -> asyncpg.Connection:
        return await connect_postgres(self._dsn)

    async def _acquire(self, hold: _SessionHold, wait: bool) -> bool:
        waited = False
        while True:
            try:
                if await hold.try_lock():
                    if not waited:
                        return True
                    # Freed, or dropped under a holder that still runs: let that one retake it.
                    await hold.unlock()
                    waited = False
                    await asyncio.sleep(self._retake_grace_seconds)
                    continue
                if not wait:
                    return False
            except _DATABASE_ERRORS as err:
                if not wait:
                    raise
                logger.warning("Waiting for the session lock of %s: %s", hold.session_id, err)
                hold.drop()
            waited = True
            await asyncio.sleep(self._poll_seconds)

    async def _guard(self, hold: _SessionHold, holder: asyncio.Task[Any]) -> None:
        """Keep the lock for as long as ``holder`` runs, or stop it."""
        while True:
            await self._until_lost(hold)
            logger.warning("Lost the session lock of %s; taking it again.", hold.session_id)
            hold.drop()
            if not await self._retake(hold):
                break
        logger.error("Another process took over %s: stopping the work here.", hold.session_id)
        mark_taken_over(holder)
        holder.cancel()

    async def _until_lost(self, hold: _SessionHold) -> None:
        lost = asyncio.Event()
        assert hold.connection is not None
        connection = hold.connection
        connection.add_termination_listener(lambda _connection: lost.set())
        while not connection.is_closed():
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(lost.wait(), self._heartbeat_seconds)
            if lost.is_set():
                return
            try:
                await connection.fetchval("SELECT 1", timeout=self._heartbeat_seconds)
            except _DATABASE_ERRORS:
                return

    async def _retake(self, hold: _SessionHold) -> bool:
        """Lock again, however long the database is away; False when another process has it."""
        refused = 0
        while True:
            try:
                await hold.end_lost_backend()
                if await hold.try_lock():
                    return True
                # A waiter holds a freed lock for an instant before leaving it: ask again.
                refused += 1
                if refused == _RETAKE_ATTEMPTS:
                    return False
                await asyncio.sleep(self._retake_grace_seconds / (2 * _RETAKE_ATTEMPTS))
            except _DATABASE_ERRORS as err:
                logger.warning("Cannot retake the session lock of %s: %s", hold.session_id, err)
                hold.drop()
                await asyncio.sleep(self._poll_seconds)


# A workload that ran this long was working: what ended it is a new problem, tried again soon.
STEADY_SECONDS = 60.0
MAX_RETRY_SECONDS = 300.0


def retry_delay(failures: int, first: float) -> float:
    """How long to wait after the ``failures``-th failure in a row."""
    return float(min(first * 2 ** min(max(failures - 1, 0), 16), max(MAX_RETRY_SECONDS, first)))


def describe_failure(err: BaseException) -> str:
    """An error for the log, without what its text may carry (a connection address with a ticket)."""
    return f"{type(err).__name__}: {re.sub(r'(wss?|https?)://[^ ]+', '<address>', str(err))[:300]}"


class LeaderElection:
    """Run a singleton workload on exactly one replica.

    Slack Socket Mode delivers each event to *every* open connection, so two replicas would
    answer the same message twice. The leader holds a PostgreSQL advisory lock on a dedicated
    connection; if the replica dies the connection drops and a standby takes over within one
    poll interval - there is no lease to expire. A heartbeat query notices a connection that
    died quietly, so the workload stops before a second leader starts.

    A workload that ends or fails by itself gives the lock back, so that another replica may try,
    and is started again here later and later: a revoked token is not retried every few seconds.
    """

    def __init__(
        self,
        dsn: str,
        name: str,
        *,
        poll_seconds: float = 5.0,
        heartbeat_seconds: float = 5.0,
    ) -> None:
        self._dsn = dsn
        self._name = name
        self._poll_seconds = poll_seconds
        self._heartbeat_seconds = heartbeat_seconds

    async def run(
        self,
        workload: Callable[[], Coroutine[Any, Any, None]],
        stop: Callable[[], Awaitable[None]],
    ) -> None:
        """Hold leadership and run ``workload``; ``stop`` must make it return."""
        ended_early = 0
        while True:
            pause = self._poll_seconds
            try:
                connection = await connect_postgres(self._dsn)
            except (OSError, asyncpg.PostgresError, TimeoutError) as err:
                logger.warning(
                    "Leader election (%s) cannot reach the database: %s", self._name, err
                )
                await asyncio.sleep(self._poll_seconds)
                continue
            try:
                if await connection.fetchval(
                    "SELECT pg_try_advisory_lock(hashtextextended($1, 0))", self._name
                ):
                    logger.info("This replica is now the %s leader.", self._name)
                    started = time.monotonic()
                    if await self._lead(connection, workload, stop):
                        ran_well = time.monotonic() - started >= STEADY_SECONDS
                        ended_early = 1 if ran_well else ended_early + 1
                        pause = retry_delay(ended_early, self._poll_seconds)
                        logger.warning(
                            "The %s workload ended; trying again in %.0f s.", self._name, pause
                        )
                    else:
                        logger.warning("Lost %s leadership; standing by.", self._name)
            except (OSError, asyncpg.PostgresError) as err:
                logger.warning("Leader election (%s) interrupted: %s", self._name, err)
            finally:
                with contextlib.suppress(Exception):
                    await connection.close(timeout=2)
            await asyncio.sleep(pause)

    async def _lead(
        self,
        connection: asyncpg.Connection,
        workload: Callable[[], Coroutine[Any, Any, None]],
        stop: Callable[[], Awaitable[None]],
    ) -> bool:
        """Whether the workload ended by itself, rather than because leadership was lost."""
        connection_lost = asyncio.Event()
        # Fires as soon as the server drops the session (the lock is released at that same
        # instant), so the workload stops before a standby can win the lock. The heartbeat
        # below covers a connection that died without a close notification.
        connection.add_termination_listener(lambda _connection: connection_lost.set())
        work: asyncio.Task[None] = asyncio.create_task(workload())
        lost = asyncio.create_task(connection_lost.wait())
        ended = False
        try:
            while not work.done() and not connection_lost.is_set():
                await asyncio.wait(
                    {work, lost},
                    timeout=self._heartbeat_seconds,
                    return_when=asyncio.FIRST_COMPLETED,
                )
                if work.done() or connection_lost.is_set():
                    ended = work.done()
                    break
                try:
                    await connection.fetchval("SELECT 1", timeout=self._heartbeat_seconds)
                except (OSError, asyncpg.PostgresError, TimeoutError):
                    return False
        finally:
            lost.cancel()
            await stop()
            work.cancel()
            try:
                await work
            except asyncio.CancelledError:
                pass
            except Exception as err:
                logger.error("The %s workload failed: %s", self._name, describe_failure(err))
        return ended
