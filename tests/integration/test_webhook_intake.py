"""What a signed forge or tracker delivery starts, over the real routes: one run per thing a
person did, whatever the delivery is called, and no more of its body than is allowed."""

from __future__ import annotations

import hashlib
import hmac
import json
import time
from collections.abc import AsyncIterator
from typing import Any

import pytest
from api.routers.live_missions import router as live_router
from api.routers.webhooks import router as webhooks_router
from api.services import inbound_body, trigger_intake
from api.services.built_in_missions import BUILT_IN_PREFIX
from api.services.mission_records import RunStore
from api.services.trigger_intake import missions_for

from specifications.interfaces.automation import MissionTrigger, TriggerEvent, TriggerFilter
from tests.support.missions import MissionDeployment

SECRET = "tracker-invented"
ORG = "org_intake"


@pytest.fixture
async def deployment(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[MissionDeployment]:
    for name in ("JIRA_WEBHOOK_SECRET", "LINEAR_WEBHOOK_SECRET", "GITLAB_WEBHOOK_SECRET"):
        monkeypatch.setenv(name, SECRET)
    monkeypatch.setenv("MAJORDOME_WEBHOOK_ORG_ID", ORG)
    trigger_intake.reset_memory()
    RunStore._MEMORY.clear()
    deployment = MissionDeployment(org=ORG)
    deployment.app.include_router(webhooks_router, prefix="/v1")
    deployment.app.include_router(live_router)
    yield deployment
    await deployment.quiet()
    trigger_intake.reset_memory()
    RunStore._MEMORY.clear()


def _signature(body: bytes) -> str:
    return hmac.new(SECRET.encode(), body, hashlib.sha256).hexdigest()


async def _send(
    deployment: MissionDeployment, forge: str, payload: dict[str, Any], delivery: str
) -> Any:
    body = json.dumps(payload).encode()
    headers = {
        "jira": {
            "X-Hub-Signature": f"sha256={_signature(body)}",
            "X-Atlassian-Webhook-Identifier": delivery,
        },
        "linear": {"Linear-Signature": _signature(body), "Linear-Delivery": delivery},
    }[forge]
    async with deployment.client() as client:
        return await client.post(f"/v1/webhooks/{forge}", content=body, headers=headers)


def _jira(event: str, labels: list[str], changelog: list[dict[str, str]] | None = None) -> Any:
    return {
        "webhookEvent": f"jira:{event}",
        "timestamp": time.time_ns(),
        "changelog": {"items": changelog or []},
        "issue": {"key": "OPS-1", "fields": {"summary": "s", "labels": labels}},
    }


async def test_only_a_new_issue_or_an_added_label_starts_a_run(
    deployment: MissionDeployment,
) -> None:
    await deployment.mission(
        triggers=(MissionTrigger("jira_issue", filter=TriggerFilter(labels=("agent",))),),
    )
    ignored = [
        _jira("issue_updated", ["agent"], [{"field": "assignee", "toString": "Bob"}]),
        _jira("issue_updated", ["agent"]),  # a comment, or a description
        _jira("issue_updated", ["agent", "ui"], [{"field": "labels", "fromString": "agent",
                                                  "toString": "agent ui"}]),
    ]  # fmt: skip
    for number, payload in enumerate(ignored):
        answered = (await _send(deployment, "jira", payload, f"j{number}")).json()
        assert answered["status"] == "ignored", (payload, answered)

    added = _jira(
        "issue_updated",
        ["ui", "agent"],
        [{"field": "labels", "fromString": "ui", "toString": "ui agent"}],
    )
    assert (await _send(deployment, "jira", added, "j9")).json()["status"] == "created"


def _linear(action: str, sent: float, **updated: Any) -> Any:
    return {
        "type": "Issue",
        "action": action,
        "webhookTimestamp": int(sent * 1000),
        "updatedFrom": updated,
        "data": {
            "identifier": "ENG-3",
            "title": "t",
            "labels": [{"id": "l1", "name": "agent"}],
        },
    }


async def test_linear_takes_added_labels_and_refuses_a_delivery_sent_long_ago(
    deployment: MissionDeployment,
) -> None:
    await deployment.mission(
        triggers=(MissionTrigger("linear_issue", filter=TriggerFilter(labels=("agent",))),),
    )
    now = time.time()
    for number, payload in enumerate(
        (_linear("update", now, title="old"), _linear("update", now, labelIds=["l1"]))
    ):
        assert (await _send(deployment, "linear", payload, f"l{number}")).json()["status"] == (
            "ignored"
        )
    old = await _send(deployment, "linear", _linear("create", now - 8 * 3600), "l8")
    assert old.status_code == 401
    added = _linear("update", now, labelIds=[])
    assert (await _send(deployment, "linear", added, "l9")).json()["status"] == "created"


async def test_a_captured_delivery_sent_again_under_another_id_starts_nothing(
    deployment: MissionDeployment,
) -> None:
    mission = await deployment.mission(
        triggers=(MissionTrigger("jira_issue"),),
    )
    created = _jira("issue_created", ["agent"])

    assert (await _send(deployment, "jira", created, "first")).json()["status"] == "created"
    await deployment.quiet()
    for delivery in ("another", "", "first"):
        assert (await _send(deployment, "jira", created, delivery)).json()["status"] == (
            "duplicate"
        ), delivery
    assert len(await RunStore(None).of_mission(deployment.org, mission.id)) == 1


@pytest.mark.parametrize(
    ("fields", "keeps_the_built_in"),
    [
        ({"scope": "user", "user_id": "pat"}, True),
        ({"scope": "user", "user_id": "pat", "enabled": False}, True),
        ({"enabled": False}, True),
        ({"triggers": (MissionTrigger("gitlab_issue_label"),)}, True),
        ({}, False),
    ],
)
async def test_only_a_shared_mission_that_is_on_takes_over_from_the_built_in_one(
    deployment: MissionDeployment, fields: dict[str, Any], keeps_the_built_in: bool
) -> None:
    await deployment.mission(**{"triggers": (MissionTrigger("github_issue_label"),), **fields})
    labelled = TriggerEvent(
        source="github_issue_label", repository="acme/app", number=2, labels=("ai-fix",),
        trusted=True,
    )  # fmt: skip

    taking = await missions_for(deployment.app, deployment.org, labelled)

    assert any(m.id.startswith(BUILT_IN_PREFIX) for m in taking) is keeps_the_built_in, taking


async def test_an_unsigned_body_over_the_limit_is_refused_before_it_is_all_read(
    deployment: MissionDeployment, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(inbound_body, "MAX_FORGE_WEBHOOK_BYTES", 10_000)
    monkeypatch.setattr("api.routers.webhooks.MAX_FORGE_WEBHOOK_BYTES", 10_000)
    paths = [f"/v1/webhooks/{kind}" for kind in ("github", "gitlab", "jira", "linear")] + [
        f"/v1/webhooks/missions/{deployment.org}/mission_x",
        f"/v1/live/missions/{deployment.org}/mission_x",
    ]
    for path in paths:
        read = 0

        async def chunks() -> AsyncIterator[bytes]:
            nonlocal read
            for _ in range(10_000):
                read += 1
                yield b"x" * 4_000

        async with deployment.client() as client:
            answered = await client.post(path, content=chunks())

        assert answered.status_code == 413, (path, answered.status_code, answered.text)
        assert read < 40, (path, read)
