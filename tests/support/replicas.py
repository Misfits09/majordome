"""Several API processes of one deployment in one test: the real turn engine, orchestrator and
stores. Each replica has its own memory, locks and slots; the database, the events and the
scripted model are shared.

A replica that is killed writes nothing more: ``Replica.dies`` leaves its tasks where they are and
lets its peers take over, as a SIGKILL does."""

from __future__ import annotations

import asyncio
import os
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from contextlib import contextmanager
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

from agent_core.orchestrator import AsyncReActOrchestrator
from agent_core.tools.registry import ToolRegistry
from api.bootstrap.background import take_over_lost_turns
from api.db.models import SessionQueuedMessageModel, TurnTraceModel
from api.db.session import DatabaseSessionManager, current_tenant_org_id
from api.db.store import PostgresSessionStore
from api.events import AsyncIOEventBus
from api.services.accepted_turns import live_accepted
from api.services.compaction import InMemoryCompactionStore, PostgresCompactionStore
from api.services.metrics import GlobalConcurrencyGate, SessionWriteLocks
from api.services.transcript import InMemoryTranscriptStore, PostgresTranscriptStore
from api.services.turn_trace import (
    LEASE_TTL_SECONDS,
    _live_turns,
    recover_interrupted_turns,
)
from api.services.waits import get_wait_store
from api.store import InMemorySessionStore
from api.turns.runner import outbound_webhooks
from api.turns.stop import stop_recorder, stop_turn
from api.turns.tasks import start_turn
from sandbox_driver.fake_driver import FakeSandboxDriver
from sqlalchemy import delete, update

from specifications.interfaces.events import EventType
from specifications.interfaces.llm import ChatMessage, StreamChunk
from specifications.interfaces.sandbox import ExecResult
from specifications.interfaces.session import SessionRecord
from tests.turn_harness import ScriptedModel

TEST_DB_URL = os.getenv("TEST_DATABASE_URL", "")
ADMIN_DB_URL = os.getenv("ADMIN_DATABASE_URL", "")
_INSTANCE_USERS = (
    "api.bootstrap.background",
    "api.services.accepted_turns",
    "api.services.queued_messages",
    "api.services.turn_resume",
    "api.services.turn_trace",
)


async def eventually(condition: Callable[[], Any], seconds: float = 8.0) -> None:
    """Wait for ``condition`` (sync or async) to hold."""
    async with asyncio.timeout(seconds):
        while True:
            holds = condition()
            if isinstance(holds, Awaitable):
                holds = await holds
            if holds:
                return
            await asyncio.sleep(0.01)


class Model(ScriptedModel):
    """The scripted model, which can also hang or break in the middle of its text, or have it cut
    at the output limit."""

    def __init__(self, *steps: Any) -> None:
        super().__init__(steps=list(steps))
        self.hold = asyncio.Event()
        self.streaming = asyncio.Event()

    async def chat_stream(self, request: Any) -> AsyncIterator[StreamChunk]:
        step = self.steps[self.step_index] if self.step_index < len(self.steps) else None
        if request.tools and isinstance(step, tuple) and step[0] == "cut":
            self.requests.append(request)
            self.step_index += 1
            yield StreamChunk(text_delta=step[1])
            yield StreamChunk(is_finished=True, finish_reason="length")
            return
        if not (request.tools and isinstance(step, tuple) and step[0] in ("hang", "break")):
            async for chunk in super().chat_stream(request):
                yield chunk
            return
        self.requests.append(request)
        yield StreamChunk(text_delta=step[1])
        self.streaming.set()
        if step[0] == "break":
            raise RuntimeError("the provider closed the connection")
        self.step_index += 1
        await self.hold.wait()
        yield StreamChunk(is_finished=True, finish_reason="stop")

    @property
    def work(self) -> list[Any]:
        """The requests of the agent's own steps, not those of a title, a summary..."""
        return [r for r in self.requests if r.tools]

    def last_conversation(self) -> list[tuple[str, str]]:
        said = [(m.role, m.content or "") for m in self.work[-1].messages if m.role != "system"]
        return [(role, text) for role, text in said if not text.startswith("<system-reminder>")]


class Driver(FakeSandboxDriver):
    """Commands named ``slow`` run until ``release`` is set."""

    def __init__(self) -> None:
        super().__init__()
        self.release, self.running = asyncio.Event(), asyncio.Event()

    async def exec_command(self, session_id: str, command: str, *args: Any, **kwargs: Any) -> Any:
        if command.startswith("slow"):
            self.exec_calls.append((session_id, command))
            self.running.set()
            await self.release.wait()
            return ExecResult(exit_code=0, stdout="done", stderr="", duration_ms=1)
        return await super().exec_command(session_id, command, *args, **kwargs)

    def commands(self) -> list[str]:
        return [command for _, command in self.exec_calls]


class Deployment:
    def __init__(self, *, postgres: bool, model: Model | None = None) -> None:
        suffix = uuid.uuid4().hex[:8]
        self.org, self.session_id = f"org_{suffix}", f"sess_{suffix}"
        self.db = DatabaseSessionManager(TEST_DB_URL) if postgres else None
        self.admin = DatabaseSessionManager(ADMIN_DB_URL) if postgres else None
        self.model = model or Model()
        self.driver = Driver()
        self.bus = AsyncIOEventBus()
        self.store: Any = PostgresSessionStore(self.db) if self.db else InMemorySessionStore()
        self.transcripts: Any = (
            PostgresTranscriptStore(self.db) if self.db else InMemoryTranscriptStore()
        )
        self.compactions: Any = (
            PostgresCompactionStore(self.db) if self.db else InMemoryCompactionStore()
        )
        self.webhooks: list[tuple[str, dict[str, Any]]] = []

    async def _forget_other_work(self) -> None:
        """A replica takes over what it finds in the whole database, other tests' too."""
        if self.admin is None:
            return
        async with self.admin.session() as session:
            await session.execute(delete(SessionQueuedMessageModel))
            await session.execute(delete(TurnTraceModel))

    async def open(self) -> Deployment:
        await self._forget_other_work()
        await self.store.create_session(
            SessionRecord(
                session_id=self.session_id,
                tenant_org_id=self.org,
                tenant_user_id=f"user_{self.org}",
                title="A chosen title",
            )
        )
        return self

    async def close(self) -> None:
        for manager in (self.db, self.admin):
            if manager is not None:
                await manager.close()

    async def session(self) -> SessionRecord:
        with self.tenant():
            record: SessionRecord | None = await self.store.get_session(self.session_id)
        assert record is not None
        return record

    @contextmanager
    def tenant(self) -> Iterator[None]:
        token = current_tenant_org_id.set(self.org)
        try:
            yield
        finally:
            current_tenant_org_id.reset(token)

    async def said(self, role: str = "assistant") -> list[str]:
        return [
            m.content or "" for m in (await self.session()).conversation_history if m.role == role
        ]

    async def log(self) -> list[ChatMessage]:
        messages: list[ChatMessage] = await self.transcripts.load(self.session_id, self.org)
        return messages

    def events(self, kind: EventType) -> list[dict[str, Any]]:
        events, _ = self.bus.replay_since(self.session_id, 0)
        return [e.payload for e in events if e.event_type is kind]

    def endings(self) -> list[str]:
        """The outcome each turn announced."""
        return [e["outcome"] for e in self.events(EventType.STATUS_CHANGED) if e.get("final")]

    async def ended(self, turns: int) -> None:
        async def idle() -> bool:
            return len(self.endings()) >= turns and not (await self.session()).is_processing

        await eventually(idle)

    @contextmanager
    def recording_webhooks(self) -> Iterator[None]:
        async def emit(_db: Any, _org: str, event: str, details: dict[str, Any]) -> None:
            self.webhooks.append((event, details))

        with patch.object(outbound_webhooks, "emit", emit):
            yield


class Replica:
    def __init__(self, deployment: Deployment, name: str = "a", slots: int = 4) -> None:
        self.deployment, self.name = deployment, name
        d = deployment
        registry = ToolRegistry(driver=d.driver, session_id=d.session_id)
        self.orchestrator = AsyncReActOrchestrator(
            gateway=d.model,
            registry=registry,
            transcript_store=d.transcripts,
            compaction_store=d.compactions,
        )
        self.orchestrator.record_stop = stop_recorder(d.db, d.store)
        self.gate, self.locks = GlobalConcurrencyGate(slots), SessionWriteLocks(16)
        self.state = SimpleNamespace(
            db_manager=d.db,
            session_store=d.store,
            transcript_store=d.transcripts,
            wait_store=get_wait_store(d.db),
            event_bus=d.bus,
            orchestrator=self.orchestrator,
            sandbox_driver=d.driver,
            tool_registry=registry,
            git_engine=None,
            attachment_service=None,
            global_concurrency_gate=self.gate,
            session_write_locks=self.locks,
        )
        self.app: Any = SimpleNamespace(state=self.state)

    @contextmanager
    def acting(self) -> Iterator[None]:
        """What runs inside is this replica's process: its identity, and the tenant."""
        patches = [patch(f"{module}.PROCESS_INSTANCE_ID", self.name) for module in _INSTANCE_USERS]
        for each in patches:
            each.start()
        try:
            with self.deployment.tenant():
                yield
        finally:
            for each in patches:
                each.stop()

    async def send(self, prompt: str, **choices: Any) -> asyncio.Task[None]:
        d = self.deployment
        turn = await start_turn(
            self.state,
            choices.pop("session_id", d.session_id),
            prompt,
            author_user_id=f"user_{d.org}",
            **choices,
        )
        assert turn is not None
        return turn

    async def stop(self) -> None:
        await stop_turn(self.state, self.deployment.org, self.deployment.session_id)

    def dies(self) -> None:
        """Killed: nothing it held is renewed, or given back, any more."""
        live_accepted.clear()
        _live_turns.clear()

    async def takes_over(self) -> None:
        """What a replica does once another one was killed, and silent for as long as it takes to
        be given up for dead. What a live one still renews is not affected."""
        d = self.deployment
        assert d.admin is not None
        async with d.admin.session() as session:
            await session.execute(
                update(SessionQueuedMessageModel)
                .where(
                    SessionQueuedMessageModel.session_id == d.session_id,
                    SessionQueuedMessageModel.id.not_in(live_accepted),
                )
                .values(owner_seen_at=int(time.time()) - LEASE_TTL_SECONDS - 1)
            )
        await recover_interrupted_turns(d.admin)
        await take_over_lost_turns(self.app, d.db, d.admin)
