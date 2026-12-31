"""``pytest -p tests.no_skips``: in a job that has what these tests need, a skip is a failure.

A live test that skips itself when an image or a tool is missing would otherwise leave the job
green while testing nothing.
"""

from __future__ import annotations

from collections.abc import Generator

import pytest

# Variants for a driver that this job does not have: they run in the job that does.
ELSEWHERE = ("MAJORDOME_K8S_LIVE",)


def _refuse(report: pytest.TestReport | pytest.CollectReport) -> None:
    if not report.skipped or hasattr(report, "wasxfail"):
        return
    detail = report.longrepr
    reason = str(detail[2] if isinstance(detail, tuple) else detail)
    if not any(allowed in reason for allowed in ELSEWHERE):
        report.outcome = "failed"
        report.longrepr = f"skipped where it must run: {reason}"


@pytest.hookimpl(wrapper=True)
def pytest_runtest_makereport() -> Generator[None, pytest.TestReport, pytest.TestReport]:
    report = yield
    _refuse(report)
    return report


@pytest.hookimpl(wrapper=True)
def pytest_make_collect_report() -> Generator[None, pytest.CollectReport, pytest.CollectReport]:
    report = yield
    _refuse(report)
    return report
