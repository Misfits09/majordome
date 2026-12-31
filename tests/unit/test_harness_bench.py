"""The live benchmark sums a task's turns and flags regressions against a baseline."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from scripts import harness_bench
from scripts.harness_bench import TASKS, VERIFY_PASSED, Api, _figures, _regressions, _traces, bench


def _trace(start: int, end: int, cost: float, metrics: dict[str, int]) -> dict[str, object]:
    usage = {"cost_usd": cost, "prompt_tokens": 1000, "completion_tokens": 100}
    return {"started_at": start, "ended_at": end, "tokens": {"usage": usage, "metrics": metrics}}


def test_a_tasks_figures_sum_its_turns_and_keep_the_largest_overhead() -> None:
    figures = _figures(
        [
            _trace(0, 600, 0.5, {"steps": 20, "overhead_tokens": 9000, "pushes": 1}),
            _trace(900, 1200, 0.25, {"steps": 5, "overhead_tokens": 8000, "compactions": 1}),
        ]
    )

    assert figures["turns"] == 2 and figures["minutes"] == 15.0 and figures["cost_usd"] == 0.75
    assert figures["steps"] == 25 and figures["overhead_tokens"] == 9000
    assert figures["pushes"] == 1 and figures["compactions"] == 1
    assert figures["prompt_tokens"] == 2000


def test_the_turns_of_a_long_session_are_read_as_the_api_gives_them() -> None:
    """The API refuses more than 100 at once, and a turn's metrics hold text as well: asking for
    1000 and adding everything up, the benchmark stopped at its first task."""
    metrics = {"steps": 2, "context_window": 1_000_000, "context_window_source": "provider"}
    turns = [_trace(i, i + 60, 0.01, metrics) for i in range(130)]

    def answer(request: httpx.Request) -> httpx.Response:
        limit, offset = (int(request.url.params[k]) for k in ("limit", "offset"))
        if limit > 100:
            return httpx.Response(422)
        page = {"total": len(turns), "turns": turns[offset : offset + limit]}
        return httpx.Response(200, json=page)

    api = Api("http://api", None)
    api._client = httpx.Client(base_url="http://api", transport=httpx.MockTransport(answer))
    figures = _figures(_traces(api, "s"))

    assert figures["turns"] == 130 and figures["steps"] == 260
    assert figures["context_window"] == 1_000_000


def test_a_failed_check_a_lost_summary_and_a_slower_task_are_regressions() -> None:
    baseline = [{"task": "t", "steps": 20, "minutes": 10.0, "cost_usd": 0.5}]
    lost_summary = {"compactions_without_model_summary": 1}
    report = [{"task": "t", "passed": False, "steps": 30, "minutes": 10.0, "cost_usd": 0.5,
               **lost_summary}]  # fmt: skip

    found = _regressions(report, baseline, tolerance=1.25)

    assert "t: failed its check" in found
    assert "t: a compaction had no model summary" in found
    assert "t: steps 20 -> 30" in found and not any("minutes" in f for f in found)


def test_every_task_has_a_prompt_a_working_folder_and_a_check() -> None:
    tasks = json.loads(Path(TASKS).read_text())["tasks"]
    assert len({t["id"] for t in tasks}) == len(tasks) >= 3
    for task in tasks:
        assert task["prompt"] and task["workdir"].startswith("/workspace/") and task["verify"]
        assert "Do not push" in task["prompt"], "a benchmark task never publishes"


REV = "a" * 40


class _Instance:
    """The API the benchmark drives, with a harness whose compaction can be damaged."""

    def __init__(self, *, compacts: bool = True, runs_the_check: bool = True) -> None:
        self.compacts, self.runs_the_check = compacts, runs_the_check
        self.prompts: list[str] = []
        self.windows: dict[str, int] = {"mine/*": 32_000}
        self.window_during_turns: list[dict[str, int]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path, body = request.url.path, json.loads(request.content or b"{}")
        if path == "/v1/admin/settings/models":
            if request.method == "PUT":
                self.windows = body["config"].get("context_windows", {})
            return httpx.Response(200, json={"config": {"context_windows": self.windows}})
        if path == "/v1/sessions":
            return httpx.Response(200, json={"session_id": f"s{len(self.prompts)}"})
        if request.method == "POST":
            self.prompts.append(body["prompt"])
            self.window_during_turns.append(dict(self.windows))
            return httpx.Response(200, json={})
        if path.endswith("/waits"):
            return httpx.Response(200, json=[])
        if not path.endswith("/turns"):
            return httpx.Response(200, json={"is_processing": False})
        command = f"make check && echo {VERIFY_PASSED}" if self.runs_the_check else "echo x"
        metrics = {"steps": 3, "compactions": int(self.compacts)}
        trace = {
            **_trace(0, 60, 0.1, metrics),
            "tool_calls": [
                {"name": "bash_exec", "arguments": {"command": command}, "result": VERIFY_PASSED}
            ],
        }
        return httpx.Response(200, json={"total": 1, "turns": [trace]})


def _run_bench(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, instance: _Instance
) -> tuple[int, Any]:
    task = {"id": "long", "prompt": "Clone a/b.", "workdir": "/workspace/b", "verify": "make check"}
    task |= {"rev": REV, "context_window": 60_000, "min_compactions": 1}
    (tmp_path / "tasks.json").write_text(json.dumps({"tasks": [task]}))
    (tmp_path / "baseline.json").write_text("[]")
    client = httpx.Client(base_url="http://api", transport=httpx.MockTransport(instance))

    class Fake(Api):
        def __init__(self, base: str, token: str | None) -> None:
            self._client = client

    monkeypatch.setattr(harness_bench, "Api", Fake)
    monkeypatch.setattr(harness_bench, "POLL_SECONDS", 0)
    args = argparse.Namespace(
        api="http://api", token=None, agent=None, model=None, only=None, task_minutes=1,
        tasks=str(tmp_path / "tasks.json"), report=str(tmp_path / "report.json"), history=None,
        baseline=str(tmp_path / "baseline.json"), tolerance=1.25, runs=3,
    )  # fmt: skip
    code = bench(args)
    return code, json.loads((tmp_path / "report.json").read_text())


def test_a_long_task_runs_from_its_commit_in_a_small_window(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    instance = _Instance()

    code, report = _run_bench(tmp_path, monkeypatch, instance)

    assert code == 0 and report[0]["passed"] and report[0]["runs"] == 3
    assert f"git checkout -q {REV}" in instance.prompts[0]
    assert all(window == {"*": 60_000} for window in instance.window_during_turns)
    assert instance.windows == {"mine/*": 32_000}, "the organization's own windows come back"


def test_a_harness_that_stops_compacting_is_a_regression_even_without_a_baseline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    code, _ = _run_bench(tmp_path, monkeypatch, _Instance(compacts=False))

    assert code == 1
    said = capsys.readouterr().err
    assert "long: crossed 0 compaction(s), not 1" in said
    assert "No baseline for 1 task(s)" in said


def test_a_task_does_not_pass_on_a_check_the_model_rewrote(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    code, report = _run_bench(tmp_path, monkeypatch, _Instance(runs_the_check=False))

    assert code == 1 and not report[0]["passed"]
