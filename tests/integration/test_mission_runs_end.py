"""A mission's result is delivered when its work is over, and an event starts one agent.

The real turn engine, waits, missions and webhooks in memory; only the model is scripted and the
deliveries are recorded instead of sent.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import os
import time
import uuid
from collections.abc import AsyncIterator
from dataclasses import replace
from types import SimpleNamespace
from typing import Any

import pytest
from api.db.models import MissionRunModel, OrganizationModel
from api.db.session import DatabaseSessionManager
from api.routers.webhooks import github_webhook_endpoint
from api.services import mission_delivery, shutdown
from api.services.github_watches import GithubWatchStore
from api.services.mission_checks import PRE_CHECKS_KEY
from api.services.mission_records import RunStore
from api.services.mission_runs import session_id_for, start_run
from api.services.mission_settling import settle_ended_runs
from api.services.settings import save_org_config
from api.services.waits import InMemoryWaitStore, get_wait_store
from api.turns.stop import stop_turn
from api.turns.tasks import start_queued_turns

from specifications.interfaces.automation import (
    Delivery,
    Mission,
    MissionTrigger,
    PreCheck,
    TriggerEvent,
)
from specifications.interfaces.llm import StreamChunk
from specifications.interfaces.session import SessionRecord
from tests.support.missions import WEBHOOK_SECRET, MissionDeployment

TEST_DB_URL = os.getenv("TEST_DATABASE_URL", "")
ADMIN_DB_URL = os.getenv("ADMIN_DATABASE_URL", "")
needs_db = pytest.mark.skipif(
    not (TEST_DB_URL and ADMIN_DB_URL), reason="TEST/ADMIN_DATABASE_URL not configured"
)


@pytest.fixture(params=["memory", pytest.param("postgres", marks=needs_db)])
async def deployment(request: pytest.FixtureRequest) -> AsyncIterator[MissionDeployment]:
    """The same flows in memory and on PostgreSQL, where a missing row or key is refused."""
    db = DatabaseSessionManager(TEST_DB_URL) if request.param == "postgres" else None
    made = MissionDeployment(db)
    # The sweeps read every organization, which only the schema's owner may.
    made.state.admin_db = DatabaseSessionManager(ADMIN_DB_URL) if db is not None else None
    if db is not None:
        async with made.state.admin_db.session() as session:
            slug = made.org.replace("_", "-")
            session.add(OrganizationModel(id=made.org, name=made.org, slug=slug))
    yield made
    await made.quiet()
    if db is not None:
        await made.state.admin_db.close()
        await db.close()


@pytest.fixture
def posted(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    sent: list[str] = []

    async def chat(_app: Any, _org: str, payload: dict[str, Any]) -> None:
        sent.append(payload["output"]["text"])

    monkeypatch.setitem(mission_delivery._SENDERS, "chat", chat)
    return sent


NIGHTLY = TriggerEvent(source="schedule", title="Nightly", body="Go", trusted=True)


async def _age(deployment: MissionDeployment, run_id: str, *, seconds: int) -> None:
    """The run as if it had started ``seconds`` ago, so the sweep takes it up."""
    started = int(time.time()) - seconds
    if (db := deployment.state.db_manager) is None:
        run, item = RunStore._MEMORY[run_id]
        RunStore._MEMORY[run_id] = (replace(run, started_at=started), item)
        return
    async with db.session(tenant_org_id=deployment.org) as session:
        row = await session.get(MissionRunModel, run_id)
        assert row is not None
        row.started_at = started


async def test_a_run_that_waits_delivers_what_it_found_afterwards(
    deployment: MissionDeployment, posted: list[str]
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
    await settle_ended_runs(
        deployment.app, deployment.state.admin_db
    )  # too young for the sweep: nothing
    assert posted == []
    await _age(deployment, (await deployment.run_of(mission)).id, seconds=60)
    await asyncio.gather(
        *(settle_ended_runs(deployment.app, deployment.state.admin_db) for _ in range(3))
    )

    assert posted == ["CI is green."], "once, whatever the number of sweeps"
    assert (await deployment.run_of(mission)).status == "delivered"


async def test_a_review_that_failed_leaves_its_commit_to_review(
    deployment: MissionDeployment,
) -> None:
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


PARTIAL = "The audit so far: three findings, and I am still checking the rest. " * 4


@pytest.mark.parametrize(
    ("ending", "status"), [("stopped", "cancelled"), ("cost", "failed"), ("broken", "failed")]
)
async def test_a_run_that_did_not_finish_delivers_no_half_result(
    deployment: MissionDeployment,
    posted: list[str],
    monkeypatch: pytest.MonkeyPatch,
    ending: str,
    status: str,
) -> None:
    mission = await deployment.mission()
    monkeypatch.setattr("agent_core.retry_policy.DEFAULT_RETRY_DELAYS", (0.0,))

    async def cut_short(request: Any) -> Any:
        if not request.tools:
            yield StreamChunk(text_delta="A title", is_finished=True)
            return
        yield StreamChunk(text_delta=PARTIAL)
        if ending == "broken":
            raise RuntimeError("the provider closed the connection")
        if ending == "stopped":
            running = await deployment.run_of(mission)
            await stop_turn(deployment.state, deployment.org, running.session_id)
            await asyncio.sleep(5)
        yield StreamChunk(
            tool_call_delta={
                "index": 0,
                "id": "c1",
                "function": {"name": "list_dir", "arguments": '{"path": "."}'},
            }
        )
        yield StreamChunk(
            is_finished=True,
            finish_reason="tool_calls",
            token_usage={"prompt_tokens": 1000, "completion_tokens": 900_000},
        )

    monkeypatch.setattr(deployment.model, "chat_stream", cut_short)
    if ending == "cost":
        await save_org_config(
            deployment.state.db_manager, deployment.org, "budgets", {"max_turn_cost_usd": 0.5}, []
        )
    await start_run(deployment.app, mission, NIGHTLY)
    await deployment.quiet()
    await asyncio.sleep(0.1)

    run = await deployment.run_of(mission)
    assert run.status == status and posted == []
    assert run.error and ("cost limit" in run.error) is (ending == "cost")


async def test_a_run_accepted_by_a_server_that_stops_keeps_its_pre_checks(
    deployment: MissionDeployment,
) -> None:
    mission = await deployment.mission(
        mode="review",
        triggers=(MissionTrigger("github_pr"),),
        deliveries=(Delivery("session"),),
        pre_checks=(PreCheck("lint", "make lint"),),
    )
    opened = TriggerEvent(
        source="github_pr", repository="acme/api", number=7, head_sha="abc123", trusted=True
    )
    shutdown.begin_shutdown()
    outcome = await start_run(deployment.app, mission, opened)
    await deployment.quiet()
    assert deployment.model.requests == []
    assert (await deployment.run_of(mission)).status == "running", "it is still to run"

    shutdown.reset_for_tests()  # The next server.
    assert await start_queued_turns(deployment.app, deployment.org, outcome.session_id) == 1
    await deployment.quiet()
    found = await RunStore(deployment.state.db_manager).get(deployment.org, outcome.run_id)
    assert found is not None
    item = found[1]
    assert [check["name"] for check in item[PRE_CHECKS_KEY]] == ["lint"]
    assert "lint" in str(deployment.model.requests[0].messages)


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
    signature = "sha256=" + hmac.new(WEBHOOK_SECRET.encode(), payload, hashlib.sha256).hexdigest()
    headers = {
        "x-github-event": "issue_comment",
        "x-hub-signature-256": signature,
        "x-github-delivery": uuid.uuid4().hex,
    }

    async def stream() -> AsyncIterator[bytes]:
        yield payload

    return SimpleNamespace(stream=stream, headers=headers, query_params={})


async def test_a_mention_on_a_followed_pull_request_reaches_the_agent_that_follows_it_only(
    deployment: MissionDeployment, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MAJORDOME_WEBHOOK_ORG_ID", deployment.org)
    store, following = deployment.state.session_store, f"sess_{deployment.org}"
    await store.create_session(SessionRecord(following, deployment.org, "ada", "Fix"))
    await GithubWatchStore(deployment.state.db_manager).watch(
        deployment.org, following, "acme/api", pr_number=7
    )
    request = _comment("@majordome please rename the test")
    request.app = deployment.app

    answer = await github_webhook_endpoint(request)
    await deployment.quiet()

    assert answer == {"status": "delivered", "sessions": [following]}
    sessions = await store.list_sessions(deployment.org)
    assert [s.session_id for s in sessions] == [following], "no second agent on the same branch"


async def test_a_mention_nobody_follows_still_starts_the_built_in_mission(
    deployment: MissionDeployment, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MAJORDOME_WEBHOOK_ORG_ID", deployment.org)
    request = _comment("@majordome please rename the test")
    request.app = deployment.app

    answer = await github_webhook_endpoint(request)
    await deployment.quiet()

    assert answer["status"] == "created" and answer["session_id"].startswith("gh_acme_api_7")


def test_the_memory_wait_store_is_the_one_turns_write_to() -> None:
    """Two instances would hide a run's waits from what settles it."""
    assert isinstance(get_wait_store(None), InMemoryWaitStore)
    assert get_wait_store(None) is get_wait_store(None)
