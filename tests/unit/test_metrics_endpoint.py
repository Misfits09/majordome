"""Unit tests for the dependency-free Prometheus exposition (M9.2, G3, G7)."""

from __future__ import annotations

import asyncio
import re
from pathlib import Path
from types import SimpleNamespace

import pytest
from api.services import metrics as metrics_module
from api.services.metrics import (
    METRICS,
    GlobalConcurrencyGate,
    MetricsRegistry,
    SessionWriteLocks,
    build_backpressure,
    record_tool_call,
    websocket_connection_closed,
    websocket_connection_opened,
)
from fastapi import FastAPI
from fastapi.testclient import TestClient
from llm_gateway.gateway import LiteLLMGateway
from llm_gateway.usage_totals import UsageTotals

REPOSITORY = Path(__file__).parents[2]

DOCUMENTED_SERIES = (
    "majordome_turns_total",
    "majordome_turn_duration_seconds",
    "majordome_turn_time_to_first_token_seconds",
    "majordome_tool_calls_total",
    "majordome_tool_duration_seconds",
    "majordome_model_tokens_total",
    "majordome_model_cost_usd_total",
    "majordome_websocket_connections",
    "majordome_code_index_sessions",
    "majordome_code_index_bytes",
    "majordome_code_index_hits_total",
    "majordome_code_index_misses_total",
    "majordome_code_index_evictions_total",
    "majordome_code_index_refusals_total",
    "majordome_quota_rejections_total",
    "majordome_prompt_cache_hit_ratio",
)


class _FakeCodeIndexCache:
    def stats(self) -> dict[str, int]:
        return {
            "sessions": 3,
            "bytes": 3072,
            "max_sessions": 16,
            "max_bytes": 201326592,
            "hits": 11,
            "misses": 4,
            "evictions": 2,
            "refusals": 1,
        }


class _FakeQuotaGate:
    def counters(self) -> dict[str, int]:
        return {"quota_denied": 7, "turns_admitted": 21}


class _FakeSlackAssistant:
    quota_gate = _FakeQuotaGate()


class _FakeGateway:
    def __init__(self) -> None:
        self.usage_totals = UsageTotals()
        self.usage_totals.add(
            "openrouter/deepseek/deepseek-v4.1-flash",
            prompt=1000,
            completion=200,
            cache_read=650,
            cache_creation=100,
            cost_usd=0.0123,
        )


class _FakeBotManager:
    """Two running bots: the endpoint reports their counters summed."""

    def all(self) -> list[_FakeSlackAssistant]:
        return [_FakeSlackAssistant(), _FakeSlackAssistant()]


def _build_metrics_app() -> FastAPI:
    app = FastAPI()
    app.add_api_route("/metrics", metrics_module.metrics_endpoint, methods=["GET"])
    app.state.code_index_cache = _FakeCodeIndexCache()
    app.state.slack_bot_manager = _FakeBotManager()
    app.state.llm_gateway = _FakeGateway()
    gate, locks = build_backpressure(limit=5)
    app.state.global_concurrency_gate = gate
    app.state.session_write_locks = locks
    return app


def test_metrics_endpoint_exposes_documented_series() -> None:
    app = _build_metrics_app()
    with TestClient(app) as client:
        response = client.get("/metrics")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/plain")
    body = response.text
    for series in DOCUMENTED_SERIES:
        assert series in body, f"missing documented series {series}"


@pytest.mark.parametrize(
    "file", ["deploy/helm/platform/files/alerts.yaml", "doc/operate/grafana-dashboard.json"]
)
def test_alerts_and_dashboard_read_series_that_exist(file: str) -> None:
    with TestClient(_build_metrics_app()) as client:
        served = set(re.findall(r"^# TYPE (\S+)", client.get("/metrics").text, re.MULTILINE))
    text = re.sub(r"^\s*#.*$", "", (REPOSITORY / file).read_text(), flags=re.MULTILINE)
    read = {name.removesuffix("_bucket") for name in re.findall(r"\bmajordome_\w+", text)}
    assert read
    assert read <= served


def test_metrics_reflects_code_index_and_quota_state() -> None:
    app = _build_metrics_app()
    with TestClient(app) as client:
        body = client.get("/metrics").text
    assert "majordome_code_index_sessions 3.0" in body
    assert "majordome_code_index_bytes 3072.0" in body
    assert "majordome_code_index_hits_total 11.0" in body
    assert "majordome_code_index_refusals_total 1.0" in body
    assert 'majordome_quota_rejections_total{scope="slack"} 14.0' in body


def test_metrics_computes_prompt_cache_hit_ratio_from_ledger() -> None:
    app = _build_metrics_app()
    with TestClient(app) as client:
        body = client.get("/metrics").text
    assert "majordome_prompt_cache_hit_ratio 0.65" in body
    assert (
        'majordome_model_tokens_total{model="openrouter/deepseek/deepseek-v4.1-flash",type="prompt"} 1000.0'
        in body
    )
    assert (
        'majordome_model_tokens_total{model="openrouter/deepseek/deepseek-v4.1-flash",type="cache_read"} 650.0'
        in body
    )
    assert (
        'majordome_model_cost_usd_total{model="openrouter/deepseek/deepseek-v4.1-flash"} 0.0123'
        in body
    )


async def test_a_long_running_gateway_keeps_sums_and_not_its_calls() -> None:
    gateway = LiteLLMGateway()
    for n in range(4000):
        await gateway.record_usage("org", f"user-{n}", f"unpriced/m{n % 80}", 100, 10, 40)

    held = [value for value in vars(gateway).values() if isinstance(value, (list, dict))]
    assert all(len(value) <= 100 for value in held), "nothing grows with the calls or the people"
    body = metrics_module.render_prometheus(SimpleNamespace(llm_gateway=gateway))
    prompts = dict(re.findall(r'model_tokens_total\{model="([^"]+)",type="prompt"\} (\S+)', body))
    assert len(prompts) == 51 and "other" in prompts
    assert sum(map(float, prompts.values())) == 400_000, "no call is lost"


def test_metrics_reports_concurrency_limit_and_queue_depth() -> None:
    app = _build_metrics_app()
    # No turn is running yet, so queue and active are zero but the ceiling is known.
    with TestClient(app) as client:
        body = client.get("/metrics").text
    assert "majordome_turn_concurrency_limit 5.0" in body
    assert "majordome_turn_queue_depth 0.0" in body
    assert "majordome_turn_active 0.0" in body


def test_histogram_buckets_are_cumulative() -> None:
    registry = MetricsRegistry()
    histogram = registry.histogram("demo_seconds", "demo", (0.1, 1.0, 10.0))
    histogram.observe(None, 0.05)
    histogram.observe(None, 0.5)
    histogram.observe(None, 5.0)
    rendered = "\n".join(histogram.render())
    assert 'demo_seconds_bucket{le="0.1"} 1' in rendered
    assert 'demo_seconds_bucket{le="1.0"} 2' in rendered
    assert 'demo_seconds_bucket{le="10.0"} 3' in rendered
    assert 'demo_seconds_bucket{le="+Inf"} 3' in rendered
    assert "demo_seconds_count 3" in rendered
    assert "demo_seconds_sum 5.55" in rendered


def test_series_cardinality_is_bounded() -> None:
    registry = MetricsRegistry(max_series=3)
    counter = registry.counter("demo_total", "demo", ("tool",))
    for index in range(10):
        counter.inc({"tool": f"tool_{index}"})
    assert len(counter._values) == 3
    assert counter.dropped == 7
    # The drop is observable through the registry rather than silent.
    assert registry.dropped_series() == {"demo_total": 7}
    rendered = "\n".join(counter.render())
    assert "demo_total" in rendered


@pytest.mark.asyncio
async def test_global_concurrency_gate_bounds_and_reports_depth() -> None:
    gate = GlobalConcurrencyGate(limit=1)
    entered: list[str] = []

    async def worker(name: str) -> None:
        async with gate.slot():
            entered.append(name)
            await asyncio.sleep(0.01)

    first = asyncio.create_task(worker("a"))
    await asyncio.sleep(0)  # let `a` acquire
    assert gate.active == 1
    second = asyncio.create_task(worker("b"))
    await asyncio.sleep(0)
    assert gate.queued == 1
    await asyncio.gather(first, second)
    assert gate.active == 0
    assert gate.queued == 0
    assert entered == ["a", "b"]


@pytest.mark.asyncio
async def test_session_write_locks_serialize_one_writer() -> None:
    locks = SessionWriteLocks(capacity=2)
    order: list[str] = []

    async def writer(name: str) -> None:
        async with locks.lock("session-1"):
            order.append(f"{name}-enter")
            await asyncio.sleep(0.01)
            order.append(f"{name}-exit")

    await asyncio.gather(writer("a"), writer("b"))
    # The two critical sections never interleave.
    assert order[0].endswith("-enter")
    assert order[1].endswith("-exit")
    assert order[2].endswith("-enter")
    assert order[3].endswith("-exit")


@pytest.mark.asyncio
async def test_session_write_locks_evict_idle_entries() -> None:
    locks = SessionWriteLocks(capacity=2)
    async with locks.lock("s1"):
        pass
    async with locks.lock("s2"):
        pass
    assert locks.size == 2
    async with locks.lock("s3"):
        pass
    assert locks.size == 2


def test_recording_helpers_update_the_global_registry() -> None:
    record_tool_call("file_read", duration_seconds=0.03)
    record_tool_call("file_read")
    assert METRICS.counter("majordome_tool_calls_total", "", ("tool",))._values[("file_read",)] >= 2


def test_websocket_connection_gauge_moves() -> None:
    gauge = METRICS.gauge("majordome_websocket_connections", "")
    gauge.set(None, 0.0)
    websocket_connection_opened()
    before = gauge._values[()]
    websocket_connection_closed()
    assert gauge._values[()] == before - 1


def test_operational_routes_are_attached_to_the_real_app(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The S11 endpoints must be reachable on the application object itself."""
    from api.main import app

    # Without a database to ping: what another test left there is not this one's subject.
    monkeypatch.setattr(app.state, "db_manager", None, raising=False)
    monkeypatch.setattr(app.state, "draining", False, raising=False)
    client = TestClient(app)
    try:
        assert client.get("/metrics").status_code == 200
        assert client.get("/v1/ready").status_code == 200
        assert client.post("/v1/drain").status_code == 403
    finally:
        app.state.draining = False
