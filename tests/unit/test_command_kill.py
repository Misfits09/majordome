"""Stop and a spent time budget end the command in the sandbox, not only the wait for it.

The kill itself is proven on a real container (``tests/integration/test_docker_command_kill.py``);
these cover what asks for it.
"""

from __future__ import annotations

import asyncio
import contextlib
import re
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from agent_core.dispatcher import ToolDispatcher
from sandbox_driver.exceptions import SandboxTimeoutError
from sandbox_driver.k8s_driver import K8sSandboxDriver


class _Pod:
    """A Kubernetes exec whose command never ends, or ends and keeps the stream open."""

    def __init__(self, reported: bool = False) -> None:
        self.commands: list[str] = []
        self.reported = reported
        self.running = asyncio.Event()

    async def connect(self, **kwargs: Any) -> Any:
        script = kwargs["command"][-1]
        self.commands.append(script)
        pod, first = self, len(self.commands) == 1

        class _Conn:
            async def __aenter__(self) -> _Conn:
                return self

            async def __aexit__(self, *exc: object) -> None:
                return None

            async def __aiter__(self) -> Any:
                if not first:
                    return
                if pod.reported:
                    nonce = re.search(r"mjd:(\w+):", script)[1]  # type: ignore[index]
                    yield MagicMock(data=f"\x01\x1emjd:{nonce}:0\x1e".encode())
                pod.running.set()
                await asyncio.sleep(60)

        return _Conn()


def _driver(pod: _Pod) -> K8sSandboxDriver:
    ws = MagicMock()
    ws.connect_get_namespaced_pod_exec = pod.connect
    driver = K8sSandboxDriver(namespace="ns", core_v1_api=MagicMock(), ws_core_v1_api=ws)
    driver._ensure_clients = AsyncMock(return_value=(MagicMock(), ws))  # type: ignore[method-assign]
    driver._assert_pod_running = AsyncMock()  # type: ignore[method-assign]
    driver.set_eviction_protection = AsyncMock()  # type: ignore[method-assign]
    return driver


def _kills_the_first(commands: list[str]) -> bool:
    if len(commands) != 2:
        return False
    nonce = re.search(r"mjd:(\w+):", commands[0])[1]  # type: ignore[index]
    return "kill -KILL" in commands[1] and f"{nonce}:" in commands[1]


async def test_a_cancelled_command_is_killed_in_the_pod() -> None:
    pod = _Pod()
    running = asyncio.create_task(_driver(pod).exec_command("s1", "sleep 60"))
    await pod.running.wait()

    running.cancel()
    with pytest.raises(asyncio.CancelledError):
        await running

    assert _kills_the_first(pod.commands)


async def test_a_command_past_the_client_deadline_is_killed_in_the_pod(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("sandbox_driver.k8s_driver.CLIENT_DEADLINE_MARGIN_SECONDS", -0.9)
    pod = _Pod()

    with pytest.raises(SandboxTimeoutError):
        await _driver(pod).exec_command("s1", "sleep 60", timeout_seconds=1)

    assert _kills_the_first(pod.commands)


async def test_a_finished_commands_background_work_is_not_killed() -> None:
    pod = _Pod(reported=True)
    running = asyncio.create_task(_driver(pod).exec_command("s1", "server &"))
    await pod.running.wait()

    running.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await running

    assert len(pod.commands) == 1


async def test_a_stream_closed_before_the_environment_arrived_runs_nothing() -> None:
    driver = K8sSandboxDriver(namespace="ns", core_v1_api=MagicMock(), ws_core_v1_api=MagicMock())
    argv, _ = driver._shell_command("s1", "echo ran", "/", 20, {"TOKEN": "example"})

    process = await asyncio.create_subprocess_exec(
        *argv, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE
    )
    stdout, _ = await asyncio.wait_for(process.communicate(), timeout=10)

    assert stdout == b"" and process.returncode != 0


@pytest.mark.parametrize("by", ["stop", "budget"])
async def test_a_stopped_call_is_over_once_its_command_is(by: str) -> None:
    ended: list[str] = []
    started = asyncio.Event()

    class _Registry:
        async def call_tool(self, name: str, args: dict[str, Any]) -> str:
            started.set()
            try:
                await asyncio.sleep(60)
            except asyncio.CancelledError:
                await asyncio.sleep(0.05)  # the kill in the sandbox takes a moment
                ended.append(name)
                raise
            return ""

    dispatcher = ToolDispatcher(registry=_Registry())  # type: ignore[arg-type]
    if by == "budget":
        dispatcher.tool_timeout_seconds = 0.1  # type: ignore[assignment]
    call = asyncio.create_task(dispatcher.run_guarded("s1", "bash_exec", {}))
    await started.wait()
    if by == "stop":
        call.cancel()
    with pytest.raises((asyncio.CancelledError, TimeoutError)):
        await call

    assert ended == ["bash_exec"]
