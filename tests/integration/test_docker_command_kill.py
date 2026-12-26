"""On a real container, a command whose caller stopped waiting ends, and nothing else does."""

from __future__ import annotations

import asyncio
import contextlib
import os
import shutil
import subprocess
import uuid
from collections.abc import AsyncIterator

import pytest
from agent_core.dispatcher import ToolDispatcher
from agent_core.tools.registry import ToolRegistry
from sandbox_driver import docker_driver
from sandbox_driver.docker_driver import DockerSandboxDriver
from sandbox_driver.exceptions import SandboxTimeoutError

from specifications.interfaces.sandbox import WorkspaceSpec

# Any image with ``sh``: the sandbox image when it is there, else what the variable names.
IMAGE = os.getenv("MAJORDOME_DOCKER_KILL_IMAGE", "majordome-sandbox:dev")
PREFIX = os.getenv("MAJORDOME_DOCKER_KILL_PREFIX", "majordome-kill")
pytestmark = pytest.mark.skipif(
    not shutil.which("docker")
    or subprocess.run(["docker", "image", "inspect", IMAGE], capture_output=True).returncode != 0,
    reason=f"needs Docker and {IMAGE}",
)


class _NamedDriver(DockerSandboxDriver):
    """Names what it creates after the run, so a shared Docker host shows whose it is."""

    def _get_container_name(self, session_id: str) -> str:
        return f"{PREFIX}-{session_id}"

    def _get_volume_name(self, session_id: str) -> str:
        return f"{PREFIX}-{session_id}-vol"


@pytest.fixture
async def sandbox() -> AsyncIterator[tuple[DockerSandboxDriver, str]]:
    driver = _NamedDriver(default_image=IMAGE)
    session = f"kill-{uuid.uuid4().hex[:8]}"
    await driver.ensure_workspace(WorkspaceSpec(session, "o", "u", container_image=IMAGE))
    try:
        await driver.start_sandbox(session)
        yield driver, session
    finally:
        with contextlib.suppress(Exception):
            await driver.destroy_workspace(session)


# A foreground step, a child of a nested ``timeout`` (its own process group) and a shell's own
# background job: all belong to the running command, and each would leave a file behind.
RUNNING = (
    "(sleep 4; touch late-background) & "
    "timeout 60 sh -c 'sleep 4; touch late-nested' & "
    "touch started; sleep 4; touch late"
)
# Left on purpose by an earlier command, or detached: never touched.
KEPT = (
    "(sleep 4; touch kept-background) > /dev/null 2>&1 & "
    "setsid sh -c 'sleep 4; touch kept-detached' > /dev/null 2>&1 &"
)


async def _files(driver: DockerSandboxDriver, session: str) -> set[str]:
    result = await driver.exec_command(session, "ls /workspace")
    return set(result.stdout.split())


async def _until_started(driver: DockerSandboxDriver, session: str) -> None:
    waiting = "until [ -e /workspace/started ]; do sleep 0.1; done"
    await driver.exec_command(session, waiting, timeout_seconds=30)


async def test_a_cancelled_command_ends_and_what_was_left_running_does_not(
    sandbox: tuple[DockerSandboxDriver, str],
) -> None:
    driver, session = sandbox
    await driver.exec_command(session, KEPT)
    detached = "setsid sh -c 'sleep 4; touch kept-own-detached' > /dev/null 2>&1 &"
    running = asyncio.create_task(driver.exec_command(session, f"{detached} {RUNNING}"))
    await _until_started(driver, session)

    running.cancel()
    with pytest.raises(asyncio.CancelledError):
        await running
    await asyncio.sleep(6)

    files = await _files(driver, session)
    assert {f for f in files if f.startswith("late")} == set()
    assert {"kept-background", "kept-detached", "kept-own-detached"} <= files


async def test_a_command_cancelled_as_it_starts_does_not_run(
    sandbox: tuple[DockerSandboxDriver, str],
) -> None:
    driver, session = sandbox
    for delay in (0.0, 0.01, 0.03, 0.08, 0.15):
        running = asyncio.create_task(driver.exec_command(session, "sleep 3; touch late"))
        await asyncio.sleep(delay)
        running.cancel()
        with pytest.raises(asyncio.CancelledError):
            await running
    await asyncio.sleep(5)

    assert "late" not in await _files(driver, session)


async def test_a_client_side_timeout_ends_the_command(
    sandbox: tuple[DockerSandboxDriver, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    driver, session = sandbox
    # The in-sandbox deadline does not come first, as on an image without ``timeout``.
    monkeypatch.setattr(docker_driver, "CLIENT_DEADLINE_MARGIN_SECONDS", -58)
    with pytest.raises(SandboxTimeoutError):
        await driver.exec_command(session, "sleep 4; touch late", timeout_seconds=60)
    await asyncio.sleep(4)

    assert "late" not in await _files(driver, session)


@pytest.mark.parametrize("by", ["stop", "budget"])
async def test_the_shell_tools_command_ends_with_the_call(
    sandbox: tuple[DockerSandboxDriver, str], by: str
) -> None:
    driver, session = sandbox
    registry = ToolRegistry(driver=driver, session_id=session)
    dispatcher = ToolDispatcher(registry, tool_timeout_seconds=3 if by == "budget" else 60)
    command = {"command": "touch started; sleep 5; touch late"}
    call = asyncio.create_task(dispatcher.run_guarded(session, "bash_exec", command))
    await _until_started(driver, session)

    if by == "stop":
        call.cancel()
    with pytest.raises((asyncio.CancelledError, TimeoutError)):
        await call
    await asyncio.sleep(6)

    assert "late" not in await _files(driver, session)
