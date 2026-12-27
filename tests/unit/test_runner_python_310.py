"""The runner supports Python 3.10, where ``asyncio.TimeoutError`` is not ``TimeoutError``."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]


def _python_310() -> str | None:
    if found := shutil.which("python3.10"):
        return found
    uv = shutil.which("uv")
    if uv is None:
        return None
    done = subprocess.run(
        [uv, "python", "find", "--no-project", "3.10"], capture_output=True, text=True
    )
    return done.stdout.strip() if done.returncode == 0 else None


def test_the_runners_time_limits_are_noticed_on_python_3_10() -> None:
    python = _python_310()
    if python is None:
        pytest.skip("needs a Python 3.10 (uv python install 3.10)")
    done = subprocess.run(
        [python, str(REPO / "tests" / "fixtures" / "runner" / "time_limits.py")],
        env={**os.environ, "PYTHONPATH": str(REPO / "packages" / "harness-runner" / "src")},
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert done.returncode == 0 and "noticed" in done.stdout, done.stderr[-2000:]
