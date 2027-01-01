"""Every branch the agent publishes is an audit event of its own, with what was published."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from dataclasses import replace
from typing import Any, ClassVar

import pytest
from agent_core.subagents import DEFAULT_SUBAGENT_CONFIGS
from api.services import outbound_webhooks
from api.services.audit import AuditService
from api.services.pull_request_results import _opened_since

from specifications.interfaces.git import PublishResult, PublishSpec
from specifications.interfaces.llm import StreamChunk
from tests.support.replicas import eventually
from tests.turn_harness import ScriptedModel, run_turn


class _Engine:
    """Publishes successfully or refuses, without a repository."""

    forges: ClassVar[dict[str, Any]] = {}  # GitHub only

    def __init__(self, fail: bool = False) -> None:
        self.fail = fail

    async def publish_branch(self, session_id: str, spec: PublishSpec) -> PublishResult:
        if self.fail:
            raise RuntimeError("No GitHub credential can write to acme/api.")
        return PublishResult("acme/api", "feat/x", "abc123def4567", "git_push", commits=2)


@pytest.fixture
def recorded(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    real = AuditService.record

    async def record(self: AuditService, event_type: str, **kwargs: Any) -> Any:
        events.append({"event_type": event_type, **kwargs})
        return await real(self, event_type, **kwargs)

    monkeypatch.setattr(AuditService, "record", record)
    return events


async def test_a_publication_is_audited_with_its_summary(recorded: list[dict[str, Any]]) -> None:
    await run_turn("org_pub", script=[("git_push", {})], git_engine=_Engine())

    published = [e for e in recorded if e["event_type"] == "git_publish"]
    assert len(published) == 1
    assert published[0]["tool_name"] == "git_push"
    assert published[0]["result_summary"].startswith("Pushed acme/api@feat/x")


async def test_a_refused_publication_is_not_a_publication(recorded: list[dict[str, Any]]) -> None:
    await run_turn("org_pub_fail", script=[("git_push", {})], git_engine=_Engine(fail=True))

    assert not [e for e in recorded if e["event_type"] == "git_publish"]
    assert [e for e in recorded if e["event_type"] == "tool_call"], "the call itself still is"


class _Shipper(ScriptedModel):
    """The parent delegates once; the child opens a pull request."""

    def __init__(self, *, background: bool) -> None:
        delegation = {"role": "researcher", "task": "Ship it.", "background": background}
        super().__init__(script=[("delegate_subagent", delegation)])
        self.shipped = False

    async def chat_stream(self, request: Any) -> AsyncIterator[StreamChunk]:
        child = any(tool.name == "report" for tool in request.tools or [])
        if not child or self.shipped:
            async for chunk in super().chat_stream(request):
                yield chunk
            return
        self.shipped = True
        arguments = json.dumps({"title": "Add it", "body": "Why"})
        function = {"name": "git_open_pr", "arguments": arguments}
        yield StreamChunk(
            tool_call_delta={"index": 0, "id": "call_child", "function": function},
            is_finished=True,
            finish_reason="tool_calls",
        )


@pytest.mark.parametrize("background", [False, True])
async def test_a_subagents_calls_and_pull_requests_are_recorded(
    background: bool, recorded: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def opened(*_: Any, **__: Any) -> str:
        return "Pull request opened: https://github.com/acme/api/pull/7"

    emitted: list[tuple[str, dict[str, Any]]] = []

    async def emit(_db: Any, _org: str, event: str, payload: dict[str, Any]) -> None:
        emitted.append((event, payload))

    monkeypatch.setattr("agent_core.tools.git_tools.git_open_pr", opened)
    monkeypatch.setattr(outbound_webhooks, "emit", emit)
    role = DEFAULT_SUBAGENT_CONFIGS["researcher"]
    monkeypatch.setitem(
        DEFAULT_SUBAGENT_CONFIGS,
        "researcher",
        replace(role, whitelisted_tools=[*role.whitelisted_tools, "git_open_pr"]),
    )
    org = f"org_child_{'background' if background else 'foreground'}"

    await run_turn(org, model=_Shipper(background=background), git_engine=_Engine())
    await eventually(lambda: any(event == "pr.opened" for event, _ in emitted))

    child = [e for e in recorded if (e.get("metadata") or {}).get("subagent_id")]
    assert {(e["event_type"], e["tool_name"]) for e in child} >= {
        ("tool_call", "git_open_pr"),
        ("git_publish", "git_open_pr"),
    }
    assert [p["number"] for event, p in emitted if event == "pr.opened"] == [7]
    (pull,) = await _opened_since(None, org, 0)
    assert pull.session_id == f"session_{org}"
