"""A deployment of the missions in memory: the real API routes, turn engine, waits and stores; only
the model is scripted and the sandbox fake."""

from __future__ import annotations

import asyncio
import time
import uuid
from typing import Any

import httpx
from agent_core.orchestrator import AsyncReActOrchestrator
from agent_core.tools.registry import ToolRegistry
from api.db.session import DatabaseSessionManager
from api.db.store import PostgresSessionStore
from api.events import AsyncIOEventBus
from api.events_shared import PostgresEventBus
from api.middleware.auth import AuthMiddleware
from api.routers.mission_runs import router as mission_runs_router
from api.routers.missions import router as missions_router
from api.routers.session_crud import router as session_crud_router
from api.routers.sessions_list import router as sessions_list_router
from api.routers.sharing import router as sharing_router
from api.services import mission_delays, mission_settling
from api.services.cluster import ClusterRelay, ClusterSessionLocks
from api.services.metrics import GlobalConcurrencyGate, SessionWriteLocks
from api.services.mission_delivery import register_deliver_tool
from api.services.mission_records import RunStore
from api.services.missions import MissionStore
from api.services.waits import get_wait_store
from api.store import InMemorySessionStore
from api.turns.shared import _background_tasks
from fastapi import FastAPI
from git_engine.engine import GitEngine, GitEngineSettings
from sandbox_driver.fake_driver import FakeSandboxDriver

from specifications.interfaces.automation import Delivery, Mission, MissionTrigger
from specifications.interfaces.llm import StreamChunk
from tests.turn_harness import ScriptedModel

WEBHOOK_SECRET = "webhook-secret"


class MissionModel(ScriptedModel):
    down = False

    async def chat_stream(self, request: Any) -> Any:
        if self.down:
            raise RuntimeError("provider down")
        if not request.tools:
            # The session's title, asked beside the work: not a step of the script.
            yield StreamChunk(text_delta="A title", is_finished=True)
            return
        async for chunk in super().chat_stream(request):
            yield chunk


class MissionDeployment:
    """One replica. Without ``db_manager`` it keeps everything in memory; with one, and the
    ``bus`` it shares with the others, several serve the same organization (``org``)."""

    def __init__(
        self,
        db_manager: DatabaseSessionManager | None = None,
        bus: PostgresEventBus | None = None,
        dsn: str = "",
        org: str = "",
    ) -> None:
        self.org = org or f"org_run_{uuid.uuid4().hex[:8]}"
        self.model = MissionModel()
        driver = FakeSandboxDriver()
        registry = ToolRegistry(driver=driver, session_id="missions")
        self.app = FastAPI()
        self.app.add_middleware(AuthMiddleware)
        for router in (
            missions_router,
            mission_runs_router,
            session_crud_router,
            sessions_list_router,
            sharing_router,
        ):
            self.app.include_router(router)
        self.state: Any = self.app.state
        for name, service in dict(
            session_store=PostgresSessionStore(db_manager)
            if db_manager
            else InMemorySessionStore(),
            wait_store=get_wait_store(db_manager),
            event_bus=bus or AsyncIOEventBus(),
            orchestrator=AsyncReActOrchestrator(gateway=self.model, registry=registry),
            sandbox_driver=driver,
            tool_registry=registry,
            db_manager=db_manager,
            git_engine=GitEngine(settings=GitEngineSettings(github_webhook_secret=WEBHOOK_SECRET)),
            mission_store=MissionStore(db_manager),
            global_concurrency_gate=GlobalConcurrencyGate(4),
            session_write_locks=ClusterSessionLocks(dsn) if dsn else SessionWriteLocks(16),
        ).items():
            setattr(self.state, name, service)
        if bus is not None:
            self.state.orchestrator.cluster_relay = ClusterRelay(bus, self.state.orchestrator)
        register_deliver_tool(self.app, registry)

    async def mission(self, **fields: Any) -> Mission:
        wanted = Mission(
            id="",
            org_id=self.org,
            instructions="Do it",
            **{
                "scope": "org",
                "name": "Nightly",
                "triggers": (MissionTrigger("schedule", schedule="0 3 * * *"),),
                "deliveries": (Delivery("chat", channel="C0123ABCD"),),
                **fields,
            },
        )
        return await self.state.mission_store.create(wanted, {})

    def client(self, user: str = "boss", role: str = "admin") -> httpx.AsyncClient:
        """HTTP calls to the missions API as a member, in the turns' own event loop."""
        return httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.app),
            base_url="http://api",
            headers={
                "X-Tenant-Org-Id": self.org,
                "X-Tenant-User-Id": user,
                "X-User-Role": role,
            },
        )

    async def run_of(self, mission: Mission) -> Any:
        [run] = await RunStore(self.state.db_manager).of_mission(self.org, mission.id)
        return run

    async def quiet(self, seconds: float = 5.0) -> None:
        """Until no turn runs, no run is being settled and nothing more is spawned."""
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            await asyncio.sleep(0.05)
            spawned = (
                *_background_tasks,
                *mission_settling._background,
                *mission_delays._background,
            )
            if not [t for t in spawned if not t.done()]:
                await asyncio.sleep(0.05)
                return
