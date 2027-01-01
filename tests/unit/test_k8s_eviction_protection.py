"""A pod stays protected from eviction while any command runs or background processes hold it."""

from __future__ import annotations

import asyncio
import json
import time
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from kubernetes_asyncio.stream import ws_client
from sandbox_driver import k8s_driver
from sandbox_driver.k8s_driver import K8sSandboxDriver


def _driver(hold: asyncio.Event | None = None) -> tuple[K8sSandboxDriver, list[bool]]:
    driver = K8sSandboxDriver(namespace="ns", core_v1_api=MagicMock(), ws_core_v1_api=MagicMock())
    writes: list[bool] = []

    async def record(session_id: str, protected: bool) -> None:
        writes.append(protected)

    class _Conn:
        async def __aenter__(self) -> _Conn:
            return self

        async def __aexit__(self, *exc: object) -> None:
            return None

        async def send_bytes(self, data: bytes) -> None:
            return None

        async def __aiter__(self) -> Any:
            if hold is not None:
                await hold.wait()
            status = json.dumps({"status": "Success"}).encode()
            yield MagicMock(data=bytes([ws_client.ERROR_CHANNEL]) + status)

    ws = MagicMock()
    ws.connect_get_namespaced_pod_exec = AsyncMock(side_effect=lambda **_: _Conn())
    driver._ensure_clients = AsyncMock(return_value=(MagicMock(), ws))  # type: ignore[method-assign]
    driver._assert_pod_running = AsyncMock()  # type: ignore[method-assign]
    driver.set_eviction_protection = record  # type: ignore[method-assign]
    return driver, writes


async def test_overlapping_commands_protect_once_and_release_once() -> None:
    release = asyncio.Event()
    driver, writes = _driver(release)

    first = asyncio.create_task(driver.exec_command("s1", "sleep a"))
    second = asyncio.create_task(driver.exec_command("s1", "sleep b"))
    await asyncio.sleep(0.05)
    assert writes == [True], "protected once while both run"
    release.set()
    await asyncio.gather(first, second)

    assert writes == [True, False], "released once, after the last one ended"


async def test_background_processes_keep_the_pod_protected_until_their_hold_ends() -> None:
    driver, writes = _driver()

    driver.hold_awake("s1", 60)
    await asyncio.sleep(0)
    await driver.exec_command("s1", "true")
    assert writes == [True], "held: a finished command does not release the pod"

    driver.hold_awake("s1", 0)
    await asyncio.sleep(0)
    assert writes == [True, False]


async def test_a_pod_left_protected_by_a_process_that_ended_is_released() -> None:
    written: dict[str, str] = {}
    gone = K8sSandboxDriver(namespace="ns", core_v1_api=MagicMock(), ws_core_v1_api=MagicMock())
    gone._running_commands["s1"] = 1

    async def keep(*, body: dict[str, Any], **_: Any) -> None:
        written.update(body["metadata"]["annotations"])

    core = MagicMock()
    core.patch_namespaced_pod = AsyncMock(side_effect=keep)
    gone._ensure_clients = AsyncMock(return_value=(core, MagicMock()))  # type: ignore[method-assign]
    await gone.set_eviction_protection("s1", protected=True)

    pod = MagicMock()
    pod.metadata.annotations = written
    pod.metadata.labels = {}
    core.read_namespaced_pod = AsyncMock(return_value=pod)
    core.list_namespaced_pod = AsyncMock(return_value=MagicMock(items=[pod]))
    core.list_namespaced_persistent_volume_claim = AsyncMock(return_value=MagicMock(items=[]))
    fresh = K8sSandboxDriver(namespace="ns", core_v1_api=core, ws_core_v1_api=MagicMock())
    fresh._ensure_clients = gone._ensure_clients  # type: ignore[method-assign]

    # While the lease is live another replica leaves the pod alone.
    await fresh.adopt_existing_sandboxes()
    assert await fresh._is_used_elsewhere("s1")
    assert written["cluster-autoscaler.kubernetes.io/safe-to-evict"] == "false"

    with patch("sandbox_driver.k8s_driver.time.time", return_value=time.time() + 3600):
        await fresh.adopt_existing_sandboxes()
        assert not await fresh._is_used_elsewhere("s1")
    assert written["cluster-autoscaler.kubernetes.io/safe-to-evict"] == "true"
    assert written["karpenter.sh/do-not-disrupt"] == "false"


async def test_a_running_command_renews_its_lease(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(k8s_driver, "PROTECTION_RENEW_SECONDS", 0.01)
    release = asyncio.Event()
    driver, writes = _driver(release)

    running = asyncio.create_task(driver.exec_command("s1", "sleep a"))
    await asyncio.sleep(0.1)
    assert len(writes) > 2 and all(writes)
    release.set()
    await running
    ended = len(writes)
    await asyncio.sleep(0.05)

    assert writes[-1] is False and len(writes) == ended
