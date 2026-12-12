"""A mission's result is delivered when its work is over, and an event starts one agent.

The real turn engine, waits, missions and webhooks in memory; only the model is scripted and the
deliveries are recorded instead of sent.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import time
import uuid
from dataclasses import replace
from types import SimpleNamespace
from typing import Any

import pytest
from agent_core.orchestrator import AsyncReActOrchestrator
from agent_core.tools.registry import ToolRegistry
from api.events import AsyncIOEventBus
from api.routers.webhooks import github_webhook_endpoint
from api.services import mission_delivery
from api.services.github_watches import GithubWatchStore
from api.services.metrics import GlobalConcurrencyGate, SessionWriteLocks
from api.services.mission_delivery import register_deliver_tool
from api.services.mission_records import RunStore
from api.services.mission_runs import session_id_for, start_run
from api.services.mission_settling import settle_ended_runs
from api.services.missions import MissionStore
from api.services.waits import InMemoryWaitStore, get_wait_store
from api.store import InMemorySessionStore
from api.turns.shared import _background_tasks
from git_engine.engine import GitEngine, GitEngineSettings
from sandbox_driver.fake_driver import FakeSandboxDriver

from specifications.interfaces.automation import (
    Delivery,
    Mission,
    MissionTrigger,
    TriggerEvent,
)
from specifications.interfaces.llm import StreamChunk
from specifications.interfaces.session import SessionRecord
from tests.turn_harness import ScriptedModel

SECRET = "webhook-secret"


class _Model(ScriptedModel):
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


class _Deployment:
    def __init__(self) -> None:
        self.org = f"org_run_{uuid.uuid4().hex[:8]}"
        self.model = _Model()
        driver = FakeSandboxDriver()
        registry = ToolRegistry(driver=driver, session_id="missions")
        self.state: Any = SimpleNamespace(
            session_store=InMemorySessionStore(),
            wait_store=get_wait_store(None),
            event_bus=AsyncIOEventBus(),
            orchestrator=AsyncReActOrchestrator(gateway=self.model, registry=registry),
            sandbox_driver=driver,
            tool_registry=registry,
            db_manager=None,
            git_engine=GitEngine(settings=GitEngineSettings(github_webhook_secret=SECRET)),
            mission_store=MissionStore(None),
            global_concurrency_gate=GlobalConcurrencyGate(4),
            session_write_locks=SessionWriteLocks(16),
        )
        self.app: Any = SimpleNamespace(state=self.state)
        register_deliver_tool(self.app, registry)

    async def mission(self, **fields: Any) -> Mission:
        wanted = Mission(
            id="",
            org_id=self.org,
            name="Nightly",
            instructions="Do it",
            scope="org",
            **{
                "triggers": (MissionTrigger("schedule", schedule="0 3 * * *"),),
                "deliveries": (Delivery("chat", channel="C0123ABCD"),),
                **fields,
            },
        )
        return await self.state.mission_store.create(wanted, {})

    async def run_of(self, mission: Mission) -> Any:
        [run] = await RunStore(None).of_mission(self.org, mission.id)
        return run

    async def quiet(self, seconds: float = 5.0) -> None:
        """Until no turn runs and nothing more is spawned."""
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            await asyncio.sleep(0.05)
            if not [t for t in _background_tasks if not t.done()]:
                await asyncio.sleep(0.05)
                return


@pytest.fixture
def deployment() -> _Deployment:
    return _Deployment()


@pytest.fixture
def posted(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    sent: list[str] = []

    async def chat(_app: Any, _org: str, payload: dict[str, Any]) -> None:
        sent.append(payload["output"]["text"])

    monkeypatch.setitem(mission_delivery._SENDERS, "chat", chat)
    return sent


NIGHTLY = TriggerEvent(source="schedule", title="Nightly", body="Go", trusted=True)


async def test_a_run_that_waits_delivers_what_it_found_afterwards(
    deployment: _Deployment, posted: list[str]
) -> None:
    """The run used to be settled at its first pause: what it went on to find was never sent."""
    mission = await deployment.mission()
    deployment.model.steps = [
        ("call", "wait_for", {"target": "time", "identifier": "1"}),
        ("call", "deliver", {"output": {"chat": {"text": "CI is green."}}}),
    ]

    await start_run(deployment.app, mission, NIGHTLY)
    await asyncio.sleep(0.6)
    assert (await deployment.run_of(mission)).status == "running" and posted == []

    await deployment.quiet()
    await settle_ended_runs(deployment.app, None)  # too young for the sweep: nothing
    assert posted == []
    run, item = RunStore._MEMORY[(await deployment.run_of(mission)).id]
    RunStore._MEMORY[run.id] = (replace(run, started_at=int(time.time()) - 60), item)
    await asyncio.gather(*(settle_ended_runs(deployment.app, None) for _ in range(3)))

    assert posted == ["CI is green."], "once, whatever the number of sweeps"
    assert (await deployment.run_of(mission)).status == "delivered"


async def test_a_review_that_failed_leaves_its_commit_to_review(deployment: _Deployment) -> None:
    mission = await deployment.mission(
        mode="review", triggers=(MissionTrigger("github_pr"),), deliveries=(Delivery("session"),)
    )
    opened = TriggerEvent(
        source="github_pr", repository="acme/api", number=7, head_sha="abc123", trusted=True
    )
    deployment.model.down = True
    first = await start_run(deployment.app, mission, opened)
    same = await start_run(deployment.app, mission, opened)
    assert (first.status, same.status) == ("created", "ignored"), "one review per commit"
    await deployment.quiet()

    deployment.model.down = False
    again = await start_run(deployment.app, mission, opened)
    await deployment.quiet()
    after = await start_run(deployment.app, mission, opened)

    assert (again.status, after.status) == ("resumed", "ignored")


def test_two_merge_requests_of_a_deep_project_are_two_sessions() -> None:
    mission = Mission(
        id="mission_abcdef123456", org_id="o", name="n", instructions="", scope="org", triggers=()
    )
    project = "a-long-company-name/platform-engineering/payments/settlement-service"
    first, second, again = (
        session_id_for(mission, TriggerEvent(source="gitlab_mr", repository=project, number=n))
        for n in (1201, 1202, 1201)
    )

    assert first != second and first == again
    assert max(len(first), len(second)) <= 64


def _comment(body: str) -> Any:
    payload = json.dumps(
        {
            "action": "created",
            "issue": {"number": 7, "title": "Fix", "pull_request": {"url": "x"}},
            "comment": {
                "body": body,
                "author_association": "MEMBER",
                "html_url": "https://github.com/acme/api/pull/7#c1",
                "user": {"login": "grace"},
            },
            "repository": {"full_name": "acme/api"},
            "sender": {"login": "grace"},
        }
    ).encode()
    signature = "sha256=" + hmac.new(SECRET.encode(), payload, hashlib.sha256).hexdigest()
    headers = {
        "x-github-event": "issue_comment",
        "x-hub-signature-256": signature,
        "x-github-delivery": uuid.uuid4().hex,
    }

    async def read() -> bytes:
        return payload

    return SimpleNamespace(body=read, headers=headers, query_params={})


async def test_a_mention_on_a_followed_pull_request_reaches_the_agent_that_follows_it_only(
    deployment: _Deployment, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MAJORDOME_WEBHOOK_ORG_ID", deployment.org)
    store, following = deployment.state.session_store, f"sess_{deployment.org}"
    await store.create_session(SessionRecord(following, deployment.org, "ada", "Fix"))
    await GithubWatchStore(None).watch(deployment.org, following, "acme/api", pr_number=7)
    request = _comment("@majordome please rename the test")
    request.app = deployment.app

    answer = await github_webhook_endpoint(request, None, None, None)
    await deployment.quiet()

    assert answer == {"status": "delivered", "sessions": [following]}
    assert list(store._sessions) == [following], "no second agent on the same branch"


async def test_a_mention_nobody_follows_still_starts_the_built_in_mission(
    deployment: _Deployment, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MAJORDOME_WEBHOOK_ORG_ID", deployment.org)
    request = _comment("@majordome please rename the test")
    request.app = deployment.app

    answer = await github_webhook_endpoint(request, None, None, None)
    await deployment.quiet()

    assert answer["status"] == "created" and answer["session_id"].startswith("gh_acme_api_7")


def test_the_memory_wait_store_is_the_one_turns_write_to() -> None:
    """Two instances would hide a run's waits from what settles it."""
    assert isinstance(get_wait_store(None), InMemoryWaitStore)
    assert get_wait_store(None) is get_wait_store(None)
