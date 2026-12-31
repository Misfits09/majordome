"""The fake sandbox as a turn leaves it before its tools run."""

from __future__ import annotations

from sandbox_driver.fake_driver import FakeSandboxDriver

from specifications.interfaces.sandbox import SandboxStatus


def running[Driver: FakeSandboxDriver](driver: Driver, *session_ids: str) -> Driver:
    """``driver`` with the sandbox of each session up (the fake refuses any other, like the rest)."""
    for session_id in session_ids:
        driver._status[session_id] = SandboxStatus.RUNNING
    return driver


def put_file(driver: FakeSandboxDriver, session_id: str, path: str, content: str) -> None:
    """Seed one file, at its path under the workspace, whether or not the sandbox runs."""
    driver._files.setdefault(session_id, dict(driver._seed))[path] = content
