"""What goes wrong shows in ``/metrics``: turns, model calls, sandboxes and HTTP answers."""

from __future__ import annotations

import re
from types import SimpleNamespace
from typing import Any

import pytest
from api.bootstrap.runtime import build_sandbox_driver
from api.main import app
from api.routers import version
from api.services.metrics import render_prometheus
from fastapi.testclient import TestClient
from llm_gateway.gateway import LiteLLMGateway
from sandbox_driver.exceptions import SandboxStartError
from sandbox_driver.fake_driver import FakeSandboxDriver

from specifications.interfaces.llm import BYOKCredentials, ChatMessage, ModelRequest
from specifications.interfaces.sandbox import WorkspaceSpec
from tests.fake_provider import FakeProvider, Reply
from tests.turn_harness import run_turn


def _value(series: str, gateway: Any = None) -> float:
    text = render_prometheus(SimpleNamespace(llm_gateway=gateway))
    found = re.search(rf"^{re.escape(series)} (\S+)$", text, re.MULTILINE)
    return float(found[1]) if found else 0.0


async def test_an_expired_key_shows_as_failed_calls_and_failed_turns(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    model = "openai/failing-metrics-model"
    failed = 'majordome_turns_total{kind="conversational",outcome="failed"}'
    completed = 'majordome_turns_total{kind="conversational",outcome="completed"}'
    before = _value(failed), _value(completed)
    gateway = LiteLLMGateway()
    monkeypatch.setenv("OPENAI_API_KEY", "invented-expired-key")
    with FakeProvider(lambda body: Reply(status=401, error="key expired")) as provider:
        monkeypatch.setenv("OPENAI_API_BASE", provider.url)
        await run_turn("failed_turn_metrics", model=gateway, model_choice=model)  # type: ignore[arg-type]

    assert (_value(failed), _value(completed)) == (before[0] + 1, before[1])
    labels = f'model="{model}",reason="credentials",key="platform"'
    assert _value(f"majordome_model_failures_total{{{labels}}}", gateway) >= 1


async def test_a_sandbox_that_does_not_start_is_counted_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def no_image(_driver: Any, _spec: WorkspaceSpec) -> None:
        raise SandboxStartError("no such image")

    monkeypatch.setattr(FakeSandboxDriver, "ensure_workspace", no_image)
    monkeypatch.setenv("DEFAULT_SANDBOX_DRIVER", "fake")
    driver = build_sandbox_driver()

    def total() -> float:
        labels = 'operation="{}",error="SandboxStartError"'
        return sum(
            _value(f"majordome_sandbox_failures_total{{{labels.format(operation)}}}")
            for operation in ("ensure_workspace", "start_sandbox")
        )

    before = total()
    with pytest.raises(SandboxStartError):
        await driver.start_sandbox("a-session")
    assert total() == before + 1


def test_answers_are_counted_by_class_and_probes_are_not(monkeypatch: pytest.MonkeyPatch) -> None:
    def broken() -> str:
        raise RuntimeError("broken")

    monkeypatch.setattr(version, "running_version", broken)
    monkeypatch.setenv("DEV_AUTH_BYPASS", "true")

    def seen(code: str) -> float:
        return _value(f'majordome_http_requests_total{{code="{code}"}}')

    client = TestClient(app, raise_server_exceptions=False)
    before = {code: seen(code) for code in ("2xx", "4xx", "5xx")}
    assert client.get("/v1/version").status_code == 500
    assert client.get("/v1/no-such-route").status_code == 404
    assert client.get("/health").status_code == 200
    assert {code: seen(code) - before[code] for code in before} == {"2xx": 0, "4xx": 1, "5xx": 1}


async def test_a_silent_or_unreachable_provider_is_counted_with_whose_key() -> None:
    gateway = LiteLLMGateway()
    replies = {"slow": Reply(delay=2.0), "down": Reply(status=503), "busy": Reply(status=429)}
    with FakeProvider(lambda body: replies[body["model"]]) as provider:
        for name in replies:
            request = ModelRequest(
                model=f"openai/{name}",
                messages=[ChatMessage(role="user", content="hello")],
                credentials=BYOKCredentials(
                    provider="openai", api_key="invented-key", api_base=provider.url
                ),
            )
            if name == "slow":
                request.timeout = 0.5  # type: ignore[attr-defined]
            async for _chunk in gateway.chat_stream(request):
                pass
    assert gateway.usage_totals.failures == {
        ("openai/slow", "timeout", "own"): 1,
        ("openai/down", "unavailable", "own"): 1,
        ("openai/busy", "rate_limit", "own"): 1,
    }
