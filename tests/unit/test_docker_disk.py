"""A sandbox that fills its Docker host's disk is stopped, alone, and its workspace kept."""

from __future__ import annotations

import time
from typing import Any
from unittest.mock import MagicMock

import pytest
import requests
from sandbox_driver.docker_disk import DISK_LIMIT_ENV
from sandbox_driver.docker_driver import DockerSandboxDriver

GIB = 1024**3


class _Engine:
    """Docker's answer about disk use, and the containers removed."""

    def __init__(self) -> None:
        self.sizes: dict[str, tuple[int, int]] = {}
        self.made_at = time.time() + 60
        self.failing = False
        self.asked = 0
        self.client = MagicMock()
        self.client.api.api_version, self.client.api.base_url = "1.52", "http+docker://localhost"
        self.client.api.get.side_effect = self._usage
        self.client.containers.get.side_effect = lambda name: MagicMock(
            remove=lambda **_: self.sizes.pop(name.removeprefix("sandbox_ctr_"), None)
        )

    def _usage(self, url: str, **_: Any) -> MagicMock:
        self.asked += 1
        assert "/v1.44/" in url, "later versions answer in another shape"
        if self.failing:
            raise requests.exceptions.ReadTimeout("busy")
        containers = [
            {
                "State": "running",
                "Created": self.made_at,
                "SizeRw": outside,
                "Labels": {"majordome.session.id": session},
                "Mounts": [{"Type": "volume", "Name": f"v_{session}", "Destination": "/workspace"}],
            }
            for session, (outside, _) in self.sizes.items()
        ]
        volumes = [
            {"Name": f"v_{session}", "UsageData": {"Size": workspace}}
            for session, (_, workspace) in self.sizes.items()
        ]
        other = {"State": "running", "SizeRw": 900 * GIB, "Labels": None, "Mounts": []}
        answer = {
            "Containers": [*containers, other],
            "Volumes": [*volumes, {"Name": "pg", "UsageData": None}],
        }
        return MagicMock(json=lambda: answer)


async def _sweep(driver: DockerSandboxDriver) -> None:
    driver._disk._next = 0.0
    await driver._stop_what_fills_the_disk()


async def test_only_what_is_over_the_limit_and_ours_is_stopped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(DISK_LIMIT_ENV, "10Gi")
    engine = _Engine()
    driver = DockerSandboxDriver(client=engine.client)
    # The engine dates containers in whole seconds: made as this process started, not before it.
    engine.made_at = int(driver._disk._since)
    for session in ("build", "data", "small"):
        driver.record_activity(session)
    everyone = {
        "build": (11 * GIB, 1),
        "data": (1, 12 * GIB),
        "small": (GIB, GIB),
        "another-installation": (50 * GIB, 0),
    }
    engine.sizes = dict(everyone)

    engine.failing = True
    await _sweep(driver)
    assert engine.sizes == everyone
    engine.failing = False
    await _sweep(driver)

    assert set(engine.sizes) == {"small", "another-installation"}
    assert "11.0 GiB elsewhere" in str(driver.take_restart_notice("build"))
    assert driver.take_restart_notice("small") is None
    engine.client.volumes.get.assert_not_called()

    # Its workspace is still over the limit: it may be cleaned up, not go on growing.
    engine.sizes["data"] = (1, 12 * GIB + 1)
    await _sweep(driver)
    assert "data" in engine.sizes
    engine.sizes["data"] = (1, 14 * GIB)
    await _sweep(driver)
    assert "data" not in engine.sizes
    engine.sizes["build"] = (11 * GIB, 1)
    await _sweep(driver)
    assert "build" not in engine.sizes, "nothing of it was left: the limit again"


async def test_a_restart_or_an_upgrade_stops_nothing_that_was_already_there(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine = _Engine()
    engine.made_at = time.time() - 3600
    driver = DockerSandboxDriver(client=engine.client)
    driver.record_activity("old")
    engine.sizes = {"old": (0, 80 * GIB)}
    await _sweep(driver)
    assert "old" in engine.sizes
    engine.sizes = {"old": (0, 82 * GIB)}
    await driver._stop_what_fills_the_disk()
    assert engine.asked == 1, "measuring reads every file: not at each sweep"

    monkeypatch.setenv(DISK_LIMIT_ENV, "0")
    await _sweep(driver)
    assert "old" in engine.sizes
    monkeypatch.setenv(DISK_LIMIT_ENV, "")
    await _sweep(driver)
    assert "old" not in engine.sizes, "it went on growing"
