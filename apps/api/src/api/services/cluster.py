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
from dataclasses import dataclass
from typing import Any

import asyncpg
from agent_core.orchestrator import AsyncReActOrchestrator

from api.db.session import current_tenant_org_id
from api.events_shared import PostgresEventBus, connect_postgres
from api.services.lock_connection import DATABASE_ERRORS, LockConnection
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


_RETAKE_ATTEMPTS = 3


@dataclass(eq=False)
class _SessionHold:
    """A session's lock, held by ``holder`` since connection ``generation``."""

    session_id: str
    holder: asyncio.Task[Any]
    generation: int


class ClusterSessionLocks(SessionWriteLocks):
    """Single-writer-per-session across every API process.

    The in-process lock still queues local contenders, so at most one task per process ever
    contends in the database. The cluster lock is a PostgreSQL session-level advisory lock. All
    those of a replica are held on one connection (``LockConnection``), so a turn that waits for a
    person for days costs the database nothing: if the process dies, the connection drops and the
    locks are released with it.

    The connection can also drop under live holders (a database failover). They are given their
    locks again on the next one; when another process has a session by then, its holder is
    cancelled. A process that had to wait leaves a freed lock alone for a moment, so that a live
    holder gets there first.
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
        self._shared = LockConnection(lambda: self._connect())
        self._holds: set[_SessionHold] = set()
        self._guard: asyncio.Task[None] | None = None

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
        async with self._shared.in_use():
            generation = await self._acquire(session_id, wait)
            if generation is None:
                yield False
                return
            holder = asyncio.current_task()
            assert holder is not None
            hold = _SessionHold(session_id, holder, generation)
            self._holds.add(hold)
            if self._guard is None:
                self._guard = asyncio.create_task(self._keep_holds())
            try:
                yield True
            finally:
                self._holds.discard(hold)
                if not self._holds and self._guard is not None:
                    self._guard.cancel()
                    self._guard = None
                await self._shared.unlock(session_id, hold.generation)

    async def _connect(self) -> asyncpg.Connection:
        return await connect_postgres(self._dsn)

    async def _acquire(self, session_id: str, wait: bool) -> int | None:
        """The connection the lock was taken on; ``None`` when it is taken and ``wait`` is false.
        A turn that finds the database away waits for it, like one that finds the lock taken."""
        waited = away = False
        while True:
            try:
                generation = await self._shared.try_lock(session_id)
                away = False
                if generation is not None:
                    if not waited:
                        return generation
                    # Freed, or dropped under a holder that still runs: let that one retake it.
                    await self._shared.unlock(session_id, generation)
                    waited = False
                    await asyncio.sleep(self._retake_grace_seconds)
                    continue
                if not wait:
                    return None
            except DATABASE_ERRORS as err:
                if not wait:
                    raise
                if not away:
                    logger.warning("Waiting for the session lock of %s: %s", session_id, err)
                away = True
            waited = True
            await asyncio.sleep(self._poll_seconds)

    async def _keep_holds(self) -> None:
        """Keep every lock for as long as its holder runs, or stop that holder."""
        while self._holds:
            # Looked at before each wait: another task may have opened a new connection already.
            lost = [h for h in self._holds if h.generation != self._shared.generation]
            if lost:
                logger.warning("Lost %d session lock(s); taking them again.", len(lost))
                await asyncio.gather(*(self._retake(hold) for hold in lost))
            else:
                await self._shared.until_lost(self._heartbeat_seconds)
        self._guard = None

    async def _retake(self, hold: _SessionHold) -> None:
        """Lock again, however long the database is away; another process has it: stop the work."""
        refused = 0
        while hold in self._holds:
            try:
                generation = await self._shared.try_lock(hold.session_id)
            except Exception as err:
                # Any error: one that ended this task would leave every running turn without the
                # lock that keeps other replicas out, and nothing would say so.
                logger.warning("Cannot retake the session lock of %s: %r", hold.session_id, err)
                await asyncio.sleep(self._poll_seconds)
                continue
            if generation is not None:
                if hold in self._holds:
                    hold.generation = generation
                else:  # Its work ended meanwhile.
                    await self._shared.unlock(hold.session_id, generation)
                return
            # A waiter holds a freed lock for an instant before leaving it: ask again.
            refused += 1
            if refused == _RETAKE_ATTEMPTS:
                logger.error(
                    "Another process took over %s: stopping the work here.", hold.session_id
                )
                self._holds.discard(hold)
                mark_taken_over(hold.holder)
                hold.holder.cancel()
                return
            await asyncio.sleep(self._retake_grace_seconds / (2 * _RETAKE_ATTEMPTS))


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
            except DATABASE_ERRORS as err:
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
            except DATABASE_ERRORS as err:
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
                except DATABASE_ERRORS:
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
