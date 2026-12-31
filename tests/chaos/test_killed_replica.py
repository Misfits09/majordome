"""An API process killed in the middle of a turn: another one finishes it without doing again
what was done."""

from __future__ import annotations

import os
import socket
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import pytest

ROOT = Path(__file__).resolve().parents[2]
TEST_DB_URL = os.getenv("TEST_DATABASE_URL", "")
ADMIN_DB_URL = os.getenv("ADMIN_DATABASE_URL", "")

pytestmark = pytest.mark.skipif(
    not (TEST_DB_URL and ADMIN_DB_URL), reason="TEST/ADMIN_DATABASE_URL not configured"
)


def _free_port() -> int:
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        return int(listener.getsockname()[1])


def _until(what: str, ready: Callable[[], Any], seconds: float = 90) -> Any:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if found := ready():
            return found
        time.sleep(0.2)
    raise AssertionError(f"timed out waiting for {what}")


class _Replica:
    def __init__(self, folder: Path, name: str, **env: str) -> None:
        port = _free_port()
        self.output = (folder / f"{name}.out").open("w")
        self.process = subprocess.Popen(
            [sys.executable, "-m", "tests.chaos.replica", str(port)],
            cwd=ROOT,
            env={
                **os.environ,
                "DATABASE_URL": TEST_DB_URL,
                "ADMIN_DATABASE_URL": ADMIN_DB_URL,
                "MAJORDOME_MODEL_STUB": "deterministic",
                "MAJORDOME_AUTO_CREATE_SCHEMA": "true",
                "MAJORDOME_AUTO_PROVISION_TENANTS": "true",
                "DEFAULT_SANDBOX_DRIVER": "fake",
                "DEV_AUTH_BYPASS": "true",
                "ENVIRONMENT": "development",
                "REPLICA_LOG": str(folder / "steps.log"),
                **env,
            },
            stdout=self.output,
            stderr=subprocess.STDOUT,
        )
        self.api = httpx.Client(base_url=f"http://127.0.0.1:{port}", timeout=30)
        _until(f"replica {name}", self._ready)

    def _ready(self) -> bool:
        assert self.process.poll() is None, Path(self.output.name).read_text()[-3000:]
        try:
            return self.api.get("/health").status_code == 200
        except httpx.TransportError:
            return False

    def kill(self) -> None:
        self.process.kill()
        self.process.wait(timeout=30)
        self.api.close()
        self.output.close()


def test_the_turn_of_a_killed_replica_is_finished_without_repeating_its_step(
    tmp_path: Path,
) -> None:
    steps = tmp_path / "steps.log"
    replicas = [_Replica(tmp_path, "first", REPLICA_HANGS="1")]
    try:
        first = replicas[0]
        replicas.append(_Replica(tmp_path, "second"))
        second = replicas[1]
        session = first.api.post("/v1/sessions", json={"title": "Crash"}).json()["session_id"]
        prompt = '[stub:call bash_exec {"command": "echo majordome-step"}]'
        asked = first.api.post(
            f"/v1/sessions/{session}/turns", json={"prompt": prompt, "permission_mode": "auto"}
        )
        assert asked.is_success, asked.text
        _until("the first replica to be mid-turn", steps.with_suffix(".hanging").exists)
        first.kill()

        def traces() -> list[dict[str, Any]]:
            return list(second.api.get(f"/v1/sessions/{session}/turns").json()["turns"])

        finished = _until(
            "the other replica to finish the turn",
            lambda: [t for t in traces() if t["status"] == "completed"],
        )
        record = second.api.get(f"/v1/sessions/{session}").json()
    finally:
        for replica in replicas:
            if replica.process.poll() is None:
                replica.kill()

    assert len(steps.read_text().split()) == 1, "the step ran once, on the replica that died"
    assert [call["name"] for t in finished for call in t["tool_calls"]] == []
    assert not record["is_processing"]
    # The model that finished was shown the step's result, and answered from it.
    assert any(
        m["role"] == "assistant" and "The step is done." in (m.get("content") or "")
        for m in record["conversation_history"]
    )
