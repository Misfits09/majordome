"""The pipeline check passes, is the same from one run to the next, and is measured."""

from __future__ import annotations

import pytest

from tests.harness.metrics_baseline import capture_metrics_baseline
from tests.harness.pipeline_tasks import PipelineResult, run_pipeline_check


def _columns(results: list[PipelineResult]) -> list[tuple[str, bool, int, int, float]]:
    """The deterministic (pass/fail, token, cost) projection that must be run-stable."""
    return [
        (r.task_id, r.passed, r.prompt_tokens, r.completion_tokens, r.cost_usd) for r in results
    ]


@pytest.mark.asyncio
async def test_every_path_of_the_pipeline_is_connected() -> None:
    failed = [(r.task_id, r.detail) for r in await run_pipeline_check() if not r.passed]
    assert not failed, failed


@pytest.mark.asyncio
async def test_the_pipeline_check_is_deterministic_across_runs() -> None:
    first = await run_pipeline_check()
    second = await run_pipeline_check()
    assert _columns(first) == _columns(second)


@pytest.mark.asyncio
async def test_pipeline_tasks_attribute_tokens_and_cost() -> None:
    results = await run_pipeline_check()
    for result in results:
        assert result.total_tokens > 0, f"{result.task_id} recorded no tokens"
        assert result.cost_usd >= 0.0
    assert sum(r.cost_usd for r in results) > 0.0, "the ledger must estimate a non-zero cost"


def test_metrics_baseline_exposes_ttft_and_cache_hit_ratio() -> None:
    """Drive a conversational and a sandbox turn, then read the TTFT and cache values off /metrics."""
    baseline = capture_metrics_baseline()

    assert baseline["series_present"]["ttft_histogram"] is True
    assert baseline["series_present"]["cache_gauge"] is True

    ttft = baseline["ttft_p95_seconds"]
    for kind, target in baseline["ttft_targets_seconds"].items():
        observed = ttft[kind]
        assert observed is not None, f"no TTFT observations recorded for {kind}"
        assert observed < target, f"TTFT p95 {kind}={observed}s exceeded target {target}s"
