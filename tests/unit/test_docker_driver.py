"""Unit tests for DockerSandboxDriver and helper utilities using mocks."""

import asyncio
import io
import tarfile
from dataclasses import replace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import docker.errors
import pytest
from sandbox_driver.docker_driver import DockerSandboxDriver
from sandbox_driver.exceptions import SandboxStartError
from sandbox_driver.patcher import apply_unified_diff
from sandbox_driver.sandbox_use import SandboxUse
from sandbox_driver.utils import (
    normalize_workspace_path,
    parse_memory_to_bytes,
)

from specifications.interfaces.sandbox import (
    ResourceLimits,
    SandboxStatus,
    WorkspaceSpec,
)


@pytest.fixture
def nothing_runs(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every sandbox answers that nothing runs in it."""
    monkeypatch.setattr(
        "sandbox_driver.replacement.sandbox_use", AsyncMock(return_value=SandboxUse())
    )


@pytest.fixture
def no_gate(monkeypatch: pytest.MonkeyPatch) -> None:
    """The container lifecycle alone; the gate in front of it is ``test_docker_egress``'s."""
    monkeypatch.setattr("sandbox_driver.docker_driver.plan_network", lambda client, spec, *_a: None)


def test_normalize_workspace_path() -> None:
    assert normalize_workspace_path("file.txt") == "/workspace/file.txt"
    assert normalize_workspace_path("/custom/file.txt") == "/custom/file.txt"
    assert normalize_workspace_path("sub/dir/file.txt") == "/workspace/sub/dir/file.txt"


def test_parse_memory_to_bytes() -> None:
    assert parse_memory_to_bytes("4Gi") == 4 * 1024 * 1024 * 1024
    assert parse_memory_to_bytes("512Mi") == 512 * 1024 * 1024
    assert parse_memory_to_bytes("2g") == 2 * 1024 * 1024 * 1024
    assert parse_memory_to_bytes("1024k") == 1024 * 1024
    assert parse_memory_to_bytes("invalid") == 4 * 1024 * 1024 * 1024


def test_apply_unified_diff_success() -> None:
    original = "line 1\nline 2\nline 3\n"
    patch = (
        "--- file.txt\n+++ file.txt\n@@ -1,3 +1,3 @@\n line 1\n-line 2\n+line 2 modified\n line 3\n"
    )
    success, result = apply_unified_diff(original, patch)
    assert success is True
    assert result == "line 1\nline 2 modified\nline 3\n"


def test_apply_unified_diff_mismatch() -> None:
    original = "different content\n"
    patch = "@@ -1,1 +1,1 @@\n-expected content\n+replacement\n"
    success, result = apply_unified_diff(original, patch)
    assert success is False
    assert result == original


@pytest.mark.asyncio
async def test_ensure_workspace_creates_volume_idempotently() -> None:
    mock_client = MagicMock()
    mock_client.volumes.get.side_effect = docker.errors.NotFound("Not found")

    driver = DockerSandboxDriver(client=mock_client)
    spec = WorkspaceSpec(
        session_id="test_session_1",
        tenant_org_id="org_1",
        tenant_user_id="user_1",
        container_image="python:3.12-slim",
        resources=ResourceLimits(cpu_cores=1.0, memory_limit="2Gi"),
    )

    await driver.ensure_workspace(spec)

    mock_client.volumes.get.assert_called_once_with("sandbox_vol_test_session_1")
    mock_client.volumes.create.assert_called_once_with(
        name="sandbox_vol_test_session_1",
        labels={
            "majordome.session.id": "test_session_1",
            "majordome.tenant.org": "org_1",
            "majordome.tenant.user": "user_1",
            "majordome.managed": "true",
        },
    )


@pytest.mark.asyncio
async def test_hibernate_sandbox_removes_container_only() -> None:
    mock_client = MagicMock()
    mock_container = MagicMock()
    mock_client.containers.get.return_value = mock_container

    driver = DockerSandboxDriver(client=mock_client)
    await driver.hibernate_sandbox("test_session_2")

    # The sandbox, then the container holding its network.
    assert [c.args[0] for c in mock_client.containers.get.call_args_list] == [
        "sandbox_ctr_test_session_2",
        "sandbox_net_test_session_2",
    ]
    assert mock_container.remove.call_count == 2
    # Named volume must not be touched during hibernate
    mock_client.volumes.get.assert_not_called()


@pytest.mark.asyncio
async def test_destroy_workspace_removes_container_and_volume() -> None:
    mock_client = MagicMock()
    mock_container = MagicMock()
    mock_volume = MagicMock()
    mock_client.containers.get.return_value = mock_container
    mock_client.volumes.get.return_value = mock_volume

    driver = DockerSandboxDriver(client=mock_client)
    await driver.destroy_workspace("test_session_3")

    assert mock_container.remove.call_count == 2
    mock_volume.remove.assert_called_once_with(force=True)

    status = await driver.get_status("test_session_3")
    assert status == SandboxStatus.DESTROYED


def _running_driver() -> DockerSandboxDriver:
    mock_client = MagicMock()
    mock_container = MagicMock()
    mock_container.status = "running"
    mock_container.id = "mock_ctr_id"
    mock_client.containers.get.return_value = mock_container
    return DockerSandboxDriver(client=mock_client)


@pytest.mark.asyncio
async def test_the_root_file_tools_switch_writes_through_the_daemon_for_the_folders_owner(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A root in the sandbox may hold no capability, and what it creates the shell cannot edit."""
    monkeypatch.setenv("SANDBOX_FILE_TOOLS_AS_ROOT", "true")
    driver = _running_driver()
    container = driver._client.containers.get.return_value
    answers = {"/workspace": b"1000 1000 755 directory\n"}
    container.exec_run.side_effect = lambda argv: (
        (0, answers[argv[-1]]) if argv[0] == "stat" and argv[-1] in answers else (1, b"")
    )
    execs: list[str] = []
    driver._sync_stream_exec = MagicMock(side_effect=lambda *a, **k: execs.append(a[1]) or 0)  # type: ignore[method-assign]

    await driver.write_file("t", "/workspace/new.txt", "hello\n")

    folder, archive = container.put_archive.call_args.args
    (entry,) = tarfile.open(fileobj=io.BytesIO(archive)).getmembers()
    assert (folder, entry.name, entry.uid, entry.gid, entry.mode) == (
        "/workspace",
        "new.txt",
        1000,
        1000,
        0o644,
    )
    assert execs == []


@pytest.mark.asyncio
async def test_command_killed_by_the_in_sandbox_deadline_is_a_timeout() -> None:
    driver = _running_driver()
    seen: list[str] = []

    def killed(_cid: str, command: str, _workdir: str, _env: object, streams: Any, *_: Any) -> int:
        seen.append(command)
        streams.feed("stdout", b"partial before the kill\n")
        return 137

    driver._sync_stream_exec = killed  # type: ignore[method-assign]

    from sandbox_driver.exceptions import SandboxTimeoutError

    with pytest.raises(SandboxTimeoutError) as raised:
        await driver.exec_command(session_id="t", command="sleep 10", timeout_seconds=0)
    assert "timeout -s KILL" in seen[0], "the deadline is enforced inside the sandbox"
    assert raised.value.stdout == "partial before the kill\n", "what it printed is kept"


@pytest.mark.asyncio
async def test_client_side_backstop_fires_when_the_stream_never_returns(monkeypatch) -> None:
    import time

    import sandbox_driver.docker_driver as module

    monkeypatch.setattr(module, "CLIENT_DEADLINE_MARGIN_SECONDS", 0)
    driver = _running_driver()
    driver._sync_stream_exec = MagicMock(side_effect=lambda *a, **k: time.sleep(1))  # type: ignore[method-assign]

    from sandbox_driver.exceptions import SandboxTimeoutError

    with pytest.raises(SandboxTimeoutError):
        await driver.exec_command(session_id="t", command="sleep 10", timeout_seconds=0)


@pytest.mark.asyncio
@pytest.mark.usefixtures("no_gate")
async def test_start_sandbox_security_hardening() -> None:
    mock_client = MagicMock()
    mock_client.containers.get.side_effect = docker.errors.NotFound("Not found")
    mock_client.images.get.return_value = MagicMock()

    driver = DockerSandboxDriver(client=mock_client)
    spec = WorkspaceSpec(
        session_id="test_sec_1",
        tenant_org_id="org_sec",
        tenant_user_id="user_sec",
        container_image="python:3.12-slim",
        resources=ResourceLimits(cpu_cores=1.0, memory_limit="2Gi"),
    )

    await driver.ensure_workspace(spec)
    await driver.start_sandbox("test_sec_1")

    mock_client.containers.run.assert_called_once()
    kwargs = mock_client.containers.run.call_args[1]
    assert kwargs["pids_limit"] == 256
    assert "NET_RAW" in kwargs["cap_drop"]
    assert "SYS_ADMIN" in kwargs["cap_drop"]
    assert "no-new-privileges:true" in kwargs["security_opt"]


def _api_error(status_code: int) -> docker.errors.APIError:
    response = MagicMock()
    response.status_code = status_code
    return docker.errors.APIError("docker api error", response=response)


def _client_without_container() -> MagicMock:
    client = MagicMock()
    client.containers.get.side_effect = docker.errors.NotFound("absent")
    client.images.get.return_value = MagicMock()
    client.containers.run.return_value = MagicMock()
    return client


@pytest.mark.asyncio
@pytest.mark.usefixtures("no_gate")
async def test_start_sandbox_reuses_an_existing_container_name_on_409() -> None:
    """A 409 conflict means a concurrent creator won the name; reuse it silently."""
    client = _client_without_container()
    client.containers.run.side_effect = _api_error(409)
    driver = DockerSandboxDriver(client=client)

    await driver.start_sandbox("session_conflict")

    assert client.containers.run.called


@pytest.mark.asyncio
@pytest.mark.usefixtures("no_gate")
async def test_start_sandbox_reports_other_api_errors() -> None:
    """Non-409 Docker failures must not be swallowed: they are a start failure the cockpit
    is told about, naming the image."""
    client = _client_without_container()
    client.containers.run.side_effect = _api_error(500)
    driver = DockerSandboxDriver(client=client)

    with pytest.raises(SandboxStartError, match=r"python:3\.12-slim"):
        await driver.start_sandbox("session_broken")


@pytest.mark.asyncio
@pytest.mark.usefixtures("no_gate")
async def test_concurrent_starts_create_exactly_one_container() -> None:
    """Per-session locking prevents the check-then-create race entirely."""
    client = _client_without_container()
    running = MagicMock()
    running.status = "running"
    client.containers.get.side_effect = None
    client.containers.get.return_value = running

    fresh_client = _client_without_container()
    created: list[str] = []

    def _run(**kwargs: object) -> MagicMock:
        created.append(str(kwargs.get("name")))
        fresh_client.containers.get.side_effect = None
        fresh_client.containers.get.return_value = running
        return MagicMock()

    fresh_client.containers.run.side_effect = _run
    driver = DockerSandboxDriver(client=fresh_client)

    await asyncio.gather(*(driver.start_sandbox("session_race") for _ in range(3)))

    assert created == ["sandbox_ctr_session_race"]
    assert fresh_client.containers.get.call_count >= 1
    assert fresh_client.containers.run.call_count == 1


def test_a_new_build_of_a_moving_tools_tag_fills_a_new_volume() -> None:
    client = MagicMock()
    client.volumes.get.side_effect = docker.errors.NotFound("absent")
    builds = iter([MagicMock(id="sha256:" + "1" * 64), MagicMock(id="sha256:" + "2" * 64)])
    client.images.pull.side_effect = lambda image: next(builds)
    driver = DockerSandboxDriver(client=client)

    first = driver._sync_harness_tools("ghcr.io/misfits09/majordome-harness-tools:dev")
    second = driver._sync_harness_tools("ghcr.io/misfits09/majordome-harness-tools:dev")

    assert first != second and client.images.pull.call_count == 2


def test_a_pinned_tools_image_is_not_pulled_again_and_offline_uses_the_local_copy() -> None:
    client = MagicMock()
    client.images.get.return_value = MagicMock(id="sha256:" + "3" * 64)
    driver = DockerSandboxDriver(client=client)

    driver._sync_harness_tools("ghcr.io/misfits09/majordome-harness-tools:0.11.2")
    client.images.pull.assert_not_called()

    client.images.pull.side_effect = docker.errors.APIError("registry unreachable")
    assert driver._sync_harness_tools("ghcr.io/misfits09/majordome-harness-tools:dev").endswith(
        "3" * 32
    )


@pytest.mark.usefixtures("nothing_runs")
@pytest.mark.asyncio
@pytest.mark.usefixtures("no_gate")
async def test_a_running_sandbox_made_to_another_specification_is_replaced() -> None:
    client = _client_without_container()
    driver = DockerSandboxDriver(client=client)
    spec = WorkspaceSpec("s1", "org", "u1", "python:3.12-slim")
    await driver.ensure_workspace(spec)
    await driver.start_sandbox("s1")
    running = MagicMock(status="running", labels=client.containers.run.call_args.kwargs["labels"])
    client.containers.get.side_effect = None
    client.containers.get.return_value = running

    await driver.start_sandbox("s1")
    running.remove.assert_not_called()

    await driver.ensure_workspace(replace(spec, resources=ResourceLimits(memory_limit="8Gi")))
    await driver.start_sandbox("s1")

    running.remove.assert_called_once_with(force=True)
    assert client.containers.run.call_args.kwargs["mem_limit"] == 8 * 1024**3
