"""A sandbox its session came back to is not put to sleep, wherever it came back."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from sandbox_driver.fake_driver import FakeSandboxDriver
from sandbox_driver.k8s_driver import K8sSandboxDriver

from specifications.interfaces.sandbox import SandboxStatus, WorkspaceSpec


async def _idle(session_id: str = "s1") -> FakeSandboxDriver:
    driver = FakeSandboxDriver()
    await driver.ensure_workspace(WorkspaceSpec(session_id, "o", "u", "img"))
    await driver.start_sandbox(session_id)
    driver._last_activity[session_id] = time.time() - 7200
    return driver


def _holds(driver: FakeSandboxDriver) -> None:
    driver.hold_awake("s1", 60, reason="turn")


def _runs_here(driver: FakeSandboxDriver) -> None:
    driver.record_activity("s1")


def _turn_elsewhere(driver: FakeSandboxDriver) -> None:
    driver.is_session_active = AsyncMock(return_value=True)


def _command_elsewhere(driver: FakeSandboxDriver) -> None:
    driver.uses["s1"] = "process\ncommand\n"


def _typing_elsewhere(driver: FakeSandboxDriver) -> None:
    driver.uses["s1"] = "terminal 4000\nterminal 12\n"


@pytest.mark.parametrize(
    "resume", [_holds, _runs_here, _turn_elsewhere, _command_elsewhere, _typing_elsewhere]
)
async def test_a_session_resumed_during_the_snapshot_keeps_its_sandbox(
    resume: Callable[[FakeSandboxDriver], None],
) -> None:
    driver = await _idle()

    async def snapshot(_: str) -> None:
        resume(driver)

    driver.before_idle_pause = snapshot
    assert await driver.pause_inactive_sandboxes() == []
    assert await driver.get_status("s1") == SandboxStatus.RUNNING


async def test_what_was_left_running_and_a_forgotten_terminal_do_not_keep_a_sandbox_awake() -> None:
    driver = await _idle()
    driver.is_session_active = AsyncMock(return_value=False)
    driver.uses["s1"] = "process\nterminal 4000\n"
    assert await driver.pause_inactive_sandboxes() == ["s1"]


def _cluster(annotations: dict[str, str]) -> tuple[K8sSandboxDriver, Any]:
    pod = SimpleNamespace(
        metadata=SimpleNamespace(
            annotations=annotations, deletion_timestamp=None, uid="u", labels={}
        ),
        status=SimpleNamespace(phase="Running", reason=None, container_statuses=[]),
        spec=SimpleNamespace(node_name="n"),
    )
    core_v1 = SimpleNamespace(
        read_namespaced_pod=AsyncMock(return_value=pod),
        delete_namespaced_pod=AsyncMock(),
        patch_namespaced_pod=AsyncMock(),
    )
    driver = K8sSandboxDriver(namespace="ns", core_v1_api=core_v1, ws_core_v1_api=MagicMock())
    driver._pod_name_of = AsyncMock(return_value="p")  # type: ignore[method-assign]
    driver._ensure_claim = AsyncMock()  # type: ignore[method-assign]
    driver._last_activity["s1"] = time.time() - 7200
    return driver, core_v1


async def test_a_pod_another_replica_took_up_during_the_snapshot_is_not_paused() -> None:
    annotations: dict[str, str] = {}
    driver, core_v1 = _cluster(annotations)

    async def snapshot(_: str) -> None:
        annotations["majordome.fly/protected-until"] = str(int(time.time()) + 300)

    driver.before_idle_pause = snapshot
    assert await driver.pause_inactive_sandboxes() == []
    core_v1.delete_namespaced_pod.assert_not_awaited()


async def test_a_start_that_finds_the_pod_running_stops_the_pause_under_way() -> None:
    driver, core_v1 = _cluster({})
    snapshotting, resumed = asyncio.Event(), asyncio.Event()

    async def snapshot(_: str) -> None:
        snapshotting.set()
        await resumed.wait()

    driver.before_idle_pause = snapshot
    sweep = asyncio.create_task(driver.pause_inactive_sandboxes())
    await snapshotting.wait()
    await driver.ensure_workspace(WorkspaceSpec("s1", "o", "u", "img"))
    await driver.start_sandbox("s1")
    resumed.set()
    assert await sweep == []
    core_v1.delete_namespaced_pod.assert_not_awaited()
