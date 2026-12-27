"""A recording ``HarnessSink`` for adapter tests."""

from __future__ import annotations

from typing import Any

from agent_core.harness.cli_tools import PlatformCall
from agent_core.harness.protocol import StepUsage

from specifications.interfaces.harness import HarnessLaunch, HarnessQuota, HarnessSpec


def launch(**fields: Any) -> HarnessLaunch:
    values: dict[str, Any] = {
        "spec": HarnessSpec(kind=fields.pop("kind", "claude_code")),
        "model": "claude-sonnet-5-5",
        "allowed_models": ("claude-sonnet-5-5", "claude-haiku-5-5"),
        "credential": None,
        "instructions": "PERSONA",
    }
    values.update(fields)
    return HarnessLaunch(**values)


class RecordingSink:
    def __init__(self, refuse: dict[str, str] | None = None) -> None:
        self.events: list[tuple[str, dict[str, Any]]] = []
        self.sent: list[str] = []
        self.gated: list[PlatformCall] = []
        self.models: list[str] = []
        self.usages: list[StepUsage] = []
        self.quotas: list[HarnessQuota] = []
        self.threads: list[str] = []
        self.changed: list[str] = []
        self.ran: list[PlatformCall] = []
        self.received: list[str] = []
        self.turned_down: list[str] = []
        self.hook_failure: str | None = None
        self._refuse = refuse or {}

    async def emit(self, event_type: str, payload: dict[str, Any]) -> None:
        self.events.append((event_type, payload))

    async def send(self, line: str) -> None:
        self.sent.append(line)

    async def gate(self, call: PlatformCall) -> str | None:
        self.gated.append(call)
        return self._refuse.get(call.name)

    async def model_seen(self, model: str) -> None:
        self.models.append(model)

    async def usage(self, step: StepUsage) -> None:
        self.usages.append(step)

    async def quota(self, quota: HarnessQuota) -> None:
        self.quotas.append(quota)

    async def thread(self, thread_id: str) -> None:
        self.threads.append(thread_id)

    async def file_changed(self, path: str) -> None:
        self.changed.append(path)

    async def taken(self, key: str) -> None:
        self.received.append(key)

    async def refused(self, key: str) -> None:
        self.turned_down.append(key)

    async def after_tool(self, call: PlatformCall, result: str) -> str | None:
        self.ran.append(call)
        return self.hook_failure

    def of(self, event_type: str) -> list[dict[str, Any]]:
        return [payload for kind, payload in self.events if kind == event_type]
