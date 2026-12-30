"""What the sandbox drivers do when something goes wrong under them: a connection that drops,
a deletion during a start, a sweep during a start, a snapshot or a volume that is not there.

The cluster and the engine are fakes here; the same behaviours run against real ones in
``tests/integration/test_sandbox_live.py``.
"""

from __future__ import annotations

import asyncio
import base64
import copy
import itertools
import re
import threading
import time
import traceback
from datetime import UTC, datetime
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import docker.errors
import pytest
from aiohttp import RequestInfo, WSServerHandshakeError
from kubernetes_asyncio.client.rest import ApiException
from kubernetes_asyncio.stream import ws_client
from multidict import CIMultiDict, CIMultiDictProxy
from sandbox_driver import k8s_driver
from sandbox_driver.docker_driver import DockerSandboxDriver
from sandbox_driver.docker_egress import EGRESS_STARTS, remove_unused_proxies
from sandbox_driver.exceptions import (
    SandboxError,
    SandboxExecutionError,
    SandboxNotFoundError,
)
from sandbox_driver.k8s_driver import K8sSandboxDriver
from sandbox_driver.profiles import PlacementProfile
from yarl import URL

from specifications.interfaces.sandbox import (
    CopiedWorkspace,
    SandboxStatus,
    WorkspaceSnapshot,
    WorkspaceSpec,
)


def _spec(session_id: str = "s1", **extra: Any) -> WorkspaceSpec:
    return WorkspaceSpec(session_id, "org", "user", container_image="img", **extra)


# -- Kubernetes ---------------------------------------------------------------


def _k8s(frames: list[bytes] | None = None) -> tuple[K8sSandboxDriver, MagicMock]:
    """A driver whose exec stream yields ``frames`` and then closes."""
    core_v1 = MagicMock()
    for name in (
        "read_namespaced_pod",
        "create_namespaced_pod",
        "delete_namespaced_pod",
        "patch_namespaced_pod",
        "read_namespaced_persistent_volume_claim",
        "create_namespaced_persistent_volume_claim",
        "patch_namespaced_persistent_volume_claim",
        "delete_namespaced_persistent_volume_claim",
    ):
        setattr(core_v1, name, AsyncMock())
    core_v1.list_namespaced_persistent_volume_claim = AsyncMock(return_value=MagicMock(items=[]))

    class _Connection:
        async def __aenter__(self) -> _Connection:
            return self

        async def __aexit__(self, *exc: object) -> None:
            return None

        async def send_bytes(self, data: bytes) -> None:
            return None

        async def __aiter__(self) -> Any:
            for frame in frames or []:
                yield MagicMock(data=frame)

    ws = MagicMock()
    ws.connect_get_namespaced_pod_exec = AsyncMock(side_effect=lambda **_: _Connection())
    driver = K8sSandboxDriver(namespace="ns", core_v1_api=core_v1, ws_core_v1_api=ws)
    driver._ensure_clients = AsyncMock(return_value=(core_v1, ws))  # type: ignore[method-assign]
    networking = MagicMock()
    networking.delete_namespaced_network_policy = AsyncMock()
    driver._networking = AsyncMock(return_value=networking)  # type: ignore[method-assign]
    driver.set_eviction_protection = AsyncMock()  # type: ignore[method-assign]
    return driver, core_v1


async def test_a_dropped_exec_connection_is_an_error_not_a_success() -> None:
    driver, _ = _k8s([bytes([ws_client.STDOUT_CHANNEL]) + b"collected 3 tests"])
    driver._assert_pod_running = AsyncMock()  # type: ignore[method-assign]

    with pytest.raises(SandboxExecutionError) as raised:
        await driver.exec_command("s1", "pytest")

    assert "collected 3 tests" in raised.value.stdout, "what arrived is kept"


@pytest.mark.parametrize("opened", ["command", "file", "terminal", "process"])
async def test_a_refused_exec_connection_tells_nobody_what_was_sent(
    opened: str, caplog: pytest.LogCaptureFixture
) -> None:
    """The client's error holds the request's URL: the whole command, and a file's content."""
    driver, _ = _k8s()
    driver._assert_pod_running = AsyncMock()  # type: ignore[method-assign]
    driver.get_status = AsyncMock(return_value=SandboxStatus.RUNNING)  # type: ignore[method-assign]
    driver._terminal_environment = AsyncMock(return_value="")  # type: ignore[method-assign]
    _, ws = await driver._ensure_clients()

    def refuse(**sent: Any) -> None:
        url = URL("wss://cluster.example.invalid/exec").with_query({"command": sent["command"][-1]})
        info = RequestInfo(url, "GET", CIMultiDictProxy(CIMultiDict()), url)
        raise WSServerHandshakeError(info, (), status=500, message=f"Invalid status {url}")

    ws.connect_get_namespaced_pod_exec.side_effect = refuse
    invented = "invented-token-for-this-test"
    calls = {
        "command": lambda: driver.exec_command("s1", f"login {invented}"),
        "file": lambda: driver.write_file("s1", "a.txt", invented),
        "terminal": lambda: driver.open_pty("s1"),
        "process": lambda: driver.open_process("s1", ["server"], {"TOKEN": invented}),
    }

    with pytest.raises(SandboxError) as raised:
        await calls[opened]()

    shown = "".join(traceback.format_exception(raised.value)) + caplog.text
    assert "cluster.example.invalid" not in shown
    assert invented not in shown and base64.b64encode(invented.encode()).decode() not in shown
    assert "WSServerHandshakeError (HTTP 500)" in shown


@pytest.mark.parametrize("restricted_before", [False, True])
async def test_destroying_a_sandbox_removes_its_network_policy(restricted_before: bool) -> None:
    """A policy left from a restricted past must go, whatever this process knows of it."""
    driver, _ = _k8s()
    driver._specs["s1"] = _spec(egress_allowlist=["example.invalid"] if restricted_before else [])

    await driver.destroy_workspace("s1")

    networking = await driver._networking()
    networking.delete_namespaced_network_policy.assert_awaited_once()


async def test_a_recreated_pod_is_protected_again_while_work_is_held() -> None:
    driver, _ = _k8s()
    driver._specs["s1"] = _spec()
    driver._create_pod_if_needed = AsyncMock(return_value=True)  # type: ignore[method-assign]
    driver._wait_for_pod_running = AsyncMock()  # type: ignore[method-assign]
    driver.hold_awake("s1", 600)
    await driver._sync_protection("s1")
    written = driver.set_eviction_protection
    written.reset_mock()  # type: ignore[attr-defined]

    await driver.start_sandbox("s1")

    written.assert_awaited_once_with("s1", protected=True)  # type: ignore[attr-defined]


# A mission's session id: too long for "-r<n>" to fit behind its claim in a label value.
LONG_ID = "mdeadbeef_acme_payments_service_and_gateway_12345"


class _Claims:
    """The namespace's volume claims, as the API keeps them: a deletion honours its
    preconditions, and one a pod still holds is only marked."""

    def __init__(self, core_v1: MagicMock, refuse: ApiException | None = None) -> None:
        self.stored: dict[str, Any] = {}
        self.held: set[str] = set()
        self.refuse = refuse
        self._versions = itertools.count(1)
        self.serve(core_v1)

    def serve(self, core_v1: MagicMock) -> None:
        core_v1.list_namespaced_persistent_volume_claim.side_effect = self._list
        core_v1.read_namespaced_persistent_volume_claim.side_effect = self._read
        core_v1.create_namespaced_persistent_volume_claim.side_effect = self._create
        core_v1.patch_namespaced_persistent_volume_claim.side_effect = self._patch
        core_v1.delete_namespaced_persistent_volume_claim.side_effect = self._delete

    def _list(self, **_: Any) -> MagicMock:
        return MagicMock(items=[copy.deepcopy(claim) for claim in self.stored.values()])

    def _read(self, name: str, **_: Any) -> Any:
        if name not in self.stored:
            raise ApiException(status=404)
        return copy.deepcopy(self.stored[name])

    def _create(self, namespace: str, body: Any) -> Any:
        if self.refuse is not None:
            raise self.refuse
        if body.metadata.name in self.stored:
            raise ApiException(status=409)
        claim = copy.deepcopy(body)
        claim.metadata.creation_timestamp = datetime.now(UTC)
        claim.metadata.uid = f"uid-{next(self._versions)}"
        claim.metadata.resource_version = str(next(self._versions))
        self.stored[claim.metadata.name] = claim
        return copy.deepcopy(claim)

    def _patch(self, name: str, namespace: str, body: dict[str, Any]) -> Any:
        self._read(name)
        meta = self.stored[name].metadata
        if body["metadata"].get("uid", meta.uid) != meta.uid:
            raise ApiException(status=409)
        labels = {**meta.labels, **body["metadata"].get("labels", {})}
        meta.labels = {key: value for key, value in labels.items() if value is not None}
        meta.resource_version = str(next(self._versions))
        return self._read(name)

    def _delete(self, name: str, body: Any = None, **_: Any) -> None:
        meta = self._read(name).metadata
        wanted = body.preconditions if body is not None else None
        if wanted is not None and (
            wanted.uid != meta.uid or wanted.resource_version not in (None, meta.resource_version)
        ):
            raise ApiException(status=409)
        if name in self.held:
            self.stored[name].metadata.deletion_timestamp = datetime.now(UTC)
        else:
            del self.stored[name]


def _restorable(
    session_id: str, claims: _Claims | None = None
) -> tuple[K8sSandboxDriver, MagicMock, _Claims]:
    """A driver on a cluster of its own, or on the one ``claims`` belongs to."""
    driver, core_v1 = _k8s()
    if claims is None:
        claims = _Claims(core_v1)
    claims.serve(core_v1)
    driver._require_snapshot = AsyncMock()  # type: ignore[method-assign]
    driver._wait_for_volume_pod = AsyncMock()  # type: ignore[method-assign]
    driver.hibernate_sandbox = AsyncMock()  # type: ignore[method-assign]
    return driver, core_v1, claims


def _snapshot(session_id: str) -> WorkspaceSnapshot:
    return WorkspaceSnapshot("snap_1", session_id, "before", 0, "vs-1", "k8s", 0)


async def test_a_restored_volume_is_named_within_a_label_value_and_stays_the_workspace() -> None:
    driver, _, claims = _restorable(LONG_ID)
    await driver.ensure_workspace(_spec(LONG_ID))
    names = list(claims.stored)

    for _ in range(2):
        await driver.restore_workspace(LONG_ID, _snapshot(LONG_ID))
        (restored,) = claims.stored
        assert len(restored) <= 63, restored
        assert restored not in names
        names.append(restored)
        assert await driver._claim_name(LONG_ID) == restored

    await driver.destroy_workspace(LONG_ID)
    assert claims.stored == {}


async def test_a_restore_after_a_restart_provisions_where_the_sandbox_is_placed() -> None:
    profiles = {"gpu": PlacementProfile(name="gpu", node_selector={"pool": "gpu"})}
    before, _, claims = _restorable("s1")
    before.profiles = profiles
    await before.ensure_workspace(_spec(profile="gpu"))

    after, core_after, _ = _restorable("s1", claims)
    after.profiles = profiles
    await after.restore_workspace("s1", _snapshot("s1"))
    await after.restore_workspace("s1", _snapshot("s1"))

    placed = [c.kwargs["body"].spec for c in core_after.create_namespaced_pod.await_args_list]
    assert [spec.node_selector for spec in placed] == [{"pool": "gpu"}] * 2


@pytest.mark.parametrize(
    ("found", "reason"),
    [
        (ApiException(status=404), "no longer exists"),
        ([{"status": {"readyToUse": False}}], "not ready"),
    ],
    ids=["gone", "not ready"],
)
async def test_a_snapshot_that_cannot_be_used_is_refused_before_any_volume_is_made(
    found: Any, reason: str
) -> None:
    """Some storage ignores the source of a claim, and would provision an empty workspace."""
    driver, core_v1, claims = _restorable("s1")
    await driver.ensure_workspace(_spec())
    kept = copy.deepcopy(claims.stored)
    core_v1.create_namespaced_persistent_volume_claim.reset_mock()
    del driver._require_snapshot  # the driver's own check, against the cluster's answer
    custom = MagicMock()
    custom.get_namespaced_custom_object = AsyncMock(side_effect=found)
    driver._snapshots_api = AsyncMock(return_value=custom)  # type: ignore[method-assign]

    with pytest.raises(SandboxError, match=reason):
        await driver.restore_workspace("s1", _snapshot("s1"))

    core_v1.create_namespaced_persistent_volume_claim.assert_not_awaited()
    assert claims.stored == kept


async def test_a_restore_the_quota_refuses_says_so_and_keeps_the_workspace() -> None:
    driver, _, claims = _restorable("s1")
    await driver.ensure_workspace(_spec())
    kept = list(claims.stored)
    claims.refuse = ApiException(status=403, reason="Forbidden")
    claims.refuse.body = '{"message": "exceeded quota: sandboxes, persistentvolumeclaims=1"}'

    with pytest.raises(SandboxError, match="exceeded quota"):
        await driver.restore_workspace("s1", _snapshot("s1"))

    assert list(claims.stored) == kept


def _slow_to_prove(driver: K8sSandboxDriver) -> tuple[asyncio.Event, asyncio.Event]:
    """The restored volume is being checked, until the second event."""
    proving, proven = asyncio.Event(), asyncio.Event()

    async def wait(*_: Any) -> None:
        proving.set()
        await proven.wait()

    driver._wait_for_volume_pod = wait  # type: ignore[method-assign]
    return proving, proven


async def test_two_replicas_restoring_one_session_never_lose_its_workspace() -> None:
    first, _, claims = _restorable("s1")
    second, _, _ = _restorable("s1", claims)
    second._wait_for_volume_pod.side_effect = SandboxError("no node")  # type: ignore[attr-defined]
    await first.ensure_workspace(_spec())
    proving, proven = _slow_to_prove(first)

    restoring = asyncio.create_task(first.restore_workspace("s1", _snapshot("s1")))
    await asyncio.wait_for(proving.wait(), 5)
    assert await second._claim_name("s1") == "pvc-session-s1", "not the workspace yet"
    with pytest.raises(SandboxError) as refused:
        await asyncio.wait_for(second.restore_workspace("s1", _snapshot("s1")), 5)
    proven.set()
    await asyncio.wait_for(restoring, 5)

    assert claims.stored, "the workspace is lost"
    assert "another restore" in str(refused.value)
    assert list(claims.stored) == ["pvc-session-s1-r1"]
    assert await second._claim_name("s1") == "pvc-session-s1-r1"


async def test_a_restore_that_was_given_up_on_does_not_replace_the_workspace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One slow enough to be taken for interrupted loses its volume, which its own pod still
    holds, and must notice before it deletes the only good one."""
    slow, _, claims = _restorable("s1")
    other, _, _ = _restorable("s1", claims)
    await slow.ensure_workspace(_spec())
    proving, proven = _slow_to_prove(slow)
    restoring = asyncio.create_task(slow.restore_workspace("s1", _snapshot("s1")))
    await asyncio.wait_for(proving.wait(), 5)

    monkeypatch.setattr(k8s_driver, "RESTORE_ABANDONED_SECONDS", 0)
    monkeypatch.setattr(k8s_driver, "CLAIM_REMOVAL_SECONDS", 0.2)
    claims.held.add("pvc-session-s1-r1")
    with pytest.raises(SandboxError, match="still being removed"):
        await asyncio.wait_for(other.restore_workspace("s1", _snapshot("s1")), 5)
    proven.set()
    with pytest.raises(SandboxError, match="left as it was"):
        await asyncio.wait_for(restoring, 5)

    assert await other._claim_name("s1") == "pvc-session-s1"
    claims.held.clear()
    del claims.stored["pvc-session-s1-r1"]
    await asyncio.wait_for(other.restore_workspace("s1", _snapshot("s1")), 5)
    assert list(claims.stored) == ["pvc-session-s1-r1"]


async def test_a_restore_that_cannot_delete_the_old_volume_still_replaces_it() -> None:
    driver, core_v1, claims = _restorable("s1")
    await driver.ensure_workspace(_spec())
    core_v1.delete_namespaced_persistent_volume_claim.side_effect = ApiException(status=500)

    await driver.restore_workspace("s1", _snapshot("s1"))
    assert await driver._claim_name("s1") == "pvc-session-s1-r1"

    claims.serve(core_v1)
    await driver.restore_workspace("s1", _snapshot("s1"))
    assert list(claims.stored) == ["pvc-session-s1-r2"], "the next restore clears what was left"


async def test_the_source_of_a_copy_cannot_be_started_while_it_is_read() -> None:
    """A source pod scheduled elsewhere during the copy could not attach the volume."""
    driver, core_v1 = _k8s()
    claims = _Claims(core_v1)
    await driver.ensure_workspace(_spec("parent"))
    core_v1.read_namespaced_pod.side_effect = ApiException(status=404)
    copying, release = asyncio.Event(), asyncio.Event()

    async def copying_files(*_: Any) -> tuple[CopiedWorkspace, str]:
        copying.set()
        await release.wait()
        return CopiedWorkspace(files=1, is_repository=False), ""

    driver._copy_between = copying_files  # type: ignore[method-assign]
    driver._create_pod_if_needed = AsyncMock(return_value=False)  # type: ignore[method-assign]
    forking = asyncio.create_task(driver.copy_workspace("parent", _spec("child")))
    await asyncio.wait_for(copying.wait(), 5)
    starting = asyncio.create_task(driver.start_sandbox("parent"))
    await asyncio.sleep(0.05)

    driver._create_pod_if_needed.assert_not_awaited()

    release.set()
    await asyncio.wait_for(asyncio.gather(forking, starting), 5)
    driver._create_pod_if_needed.assert_awaited_once()
    assert len(claims.stored) == 2


# -- Docker -------------------------------------------------------------------


class _Engine:
    """Containers and volumes by name; creating a container takes a moment, as it does."""

    def __init__(self) -> None:
        self.containers = MagicMock()
        self.volumes = MagicMock()
        self.images = MagicMock()
        self.running: dict[str, MagicMock] = {}
        self.stored: dict[str, MagicMock] = {}
        self.containers.get.side_effect = self._container
        self.containers.run.side_effect = self._run
        self.volumes.get.side_effect = self._volume
        self.volumes.create.side_effect = self._create_volume

    def _container(self, name: str) -> MagicMock:
        if name not in self.running:
            raise docker.errors.NotFound(name)
        return self.running[name]

    def _run(self, *_: Any, **kwargs: Any) -> MagicMock:
        time.sleep(0.1)
        name = kwargs["name"]
        container = self.running[name] = MagicMock(status="running")
        container.remove.side_effect = lambda **_: self.running.pop(name, None)
        return container

    def _volume(self, name: str) -> MagicMock:
        if name not in self.stored:
            raise docker.errors.NotFound(name)
        return self.stored[name]

    def _create_volume(self, name: str, **_: Any) -> None:
        volume = self.stored[name] = MagicMock()
        volume.remove.side_effect = lambda **_: self.stored.pop(name, None)


async def test_a_background_process_that_floods_its_output_does_not_hold_a_kubernetes_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The next piece is always there already: the wait for it must end all the same."""
    monkeypatch.setattr(k8s_driver, "BACKGROUND_GRACE_SECONDS", 0.1)
    driver, _ = _k8s()
    driver._assert_pod_running = AsyncMock()  # type: ignore[method-assign]
    _, ws = await driver._ensure_clients()
    stdout, stderr = (bytes([c]) for c in (ws_client.STDOUT_CHANNEL, ws_client.STDERR_CHANNEL))

    class _Flood:
        def __init__(self, command: str) -> None:
            marker = re.search(r"mjd:\w+:", command)
            assert marker is not None
            self.ended = f"\x1e{marker.group(0)}0\x1e".encode()

        async def __aenter__(self) -> _Flood:
            return self

        async def __aexit__(self, *exc: object) -> None:
            return None

        async def __aiter__(self) -> Any:
            yield MagicMock(data=stdout + b"done\n" + self.ended)
            yield MagicMock(data=stderr + self.ended)
            flood_ends = time.monotonic() + 3
            while time.monotonic() < flood_ends:
                yield MagicMock(data=stdout + b"y\n")

    ws.connect_get_namespaced_pod_exec.side_effect = lambda **sent: _Flood(sent["command"][-1])
    began = time.monotonic()

    result = await driver.exec_command("s1", "yes & echo done")

    assert time.monotonic() - began < 2
    assert result.exit_code == 0 and "still running" in result.stderr


async def test_the_output_of_a_background_process_is_read_until_docker_ends_the_stream() -> None:
    """Leaving it unread stalls the engine: the container then runs no other command."""
    driver = DockerSandboxDriver(client=MagicMock())
    driver._running_container = AsyncMock(return_value="ctr")  # type: ignore[method-assign]
    unread = 40

    def printing(*_: Any, **__: Any) -> Any:
        nonlocal unread
        command = driver._client.api.exec_create.call_args.kwargs["cmd"][-1]
        marker = re.search(r"mjd:\w+:", command)
        assert marker is not None
        ended = f"\x1e{marker.group(0)}0\x1e".encode()
        yield b"done\n" + ended, ended
        while unread:
            time.sleep(0.06)
            unread -= 1
            yield b"y\n", None

    driver._client.api.exec_start.side_effect = printing

    result = await driver.exec_command("s1", "yes & echo done")

    assert unread == 0
    assert result.exit_code == 0 and result.stdout.startswith("done\n")
    assert "still running" in result.stderr


@pytest.mark.parametrize("after", [0.0, 0.03, 0.3])
async def test_deleting_during_a_start_leaves_nothing_behind(
    monkeypatch: pytest.MonkeyPatch, after: float
) -> None:
    monkeypatch.setattr("sandbox_driver.docker_driver.plan_network", lambda client, spec, *_a: None)
    engine = _Engine()
    driver = DockerSandboxDriver(client=engine)  # type: ignore[arg-type]
    await driver.ensure_workspace(_spec())

    async def delete_later() -> None:
        await asyncio.sleep(after)
        await driver.destroy_workspace("s1")

    start, deleted = await asyncio.gather(
        driver.start_sandbox("s1"), delete_later(), return_exceptions=True
    )

    assert deleted is None
    assert start is None or isinstance(start, SandboxNotFoundError), start
    assert engine.running == {}
    assert engine.stored == {}


async def test_stopping_a_start_does_not_wait_for_the_image_to_arrive(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("sandbox_driver.docker_driver.plan_network", lambda client, spec, *_a: None)
    engine = _Engine()
    pulling, arrived = threading.Event(), threading.Event()

    def pull(image: str) -> None:
        pulling.set()
        arrived.wait(10)

    engine.images.get.side_effect = docker.errors.ImageNotFound("not here")
    engine.images.pull.side_effect = pull
    driver = DockerSandboxDriver(client=engine)  # type: ignore[arg-type]
    await driver.ensure_workspace(_spec())
    start = asyncio.create_task(driver.start_sandbox("s1"))
    try:
        assert await asyncio.to_thread(pulling.wait, 5)
        start.cancel()
        await asyncio.wait([start], timeout=2)

        assert start.cancelled()
        assert engine.running == {}
    finally:
        arrived.set()


async def test_the_sweep_waits_while_a_sandbox_is_starting() -> None:
    """A proxy exists before the sandbox that refers to it: swept then, the sandbox would run
    without a network."""
    client = MagicMock()
    proxy = MagicMock(labels={"majordome.egress.proxy": "policy-1"})
    proxy.name = "proxy-1"

    def listed(*, filters: dict[str, str], **_: Any) -> list[MagicMock]:
        return [proxy] if filters["label"] == "majordome.egress.proxy" else []

    client.containers.list.side_effect = listed

    with EGRESS_STARTS.starting():
        assert remove_unused_proxies(client) == []
    proxy.remove.assert_not_called()
    assert remove_unused_proxies(client) == ["proxy-1"]


async def test_a_snapshot_of_a_missing_workspace_fails_and_creates_nothing() -> None:
    engine = _Engine()
    driver = DockerSandboxDriver(client=engine)  # type: ignore[arg-type]

    with pytest.raises(SandboxNotFoundError):
        await driver.snapshot_workspace("unknown", "label")

    engine.containers.run.assert_not_called()
    assert engine.stored == {}


def _engine_error(status: int) -> docker.errors.APIError:
    url = f"http+docker://localhost/v1.47/containers/abc (status {status})"
    return docker.errors.APIError(
        url, response=MagicMock(status_code=status), explanation="removal is already in progress"
    )


@pytest.mark.parametrize(("status", "restored"), [(409, True), (500, False)])
async def test_a_restore_while_the_engine_refuses_to_remove_the_sandbox(
    status: int, restored: bool
) -> None:
    """409: another process is removing the same container, which is all a restore needs."""
    engine = _Engine()
    driver = DockerSandboxDriver(client=engine)  # type: ignore[arg-type]
    await driver.ensure_workspace(_spec())
    container = engine.running[driver._get_container_name("s1")] = MagicMock()
    container.remove.side_effect = _engine_error(status)
    driver._snapshot_run = MagicMock()  # type: ignore[method-assign]
    snapshot = WorkspaceSnapshot("snap_1", "s1", "x", 0, "s1-snap_1.tgz", "docker", 0)

    if restored:
        await driver.restore_workspace("s1", snapshot)
        driver._snapshot_run.assert_called_once()
        return
    with pytest.raises(SandboxError, match="could not be restored") as refused:
        await driver.restore_workspace("s1", snapshot)
    assert "http" not in str(refused.value)
    driver._snapshot_run.assert_not_called()


async def test_the_sweep_removes_only_the_helpers_no_process_waits_for() -> None:
    """An exited one still keeps the volumes it copied from being deleted."""
    engine = _Engine()
    engine.networks = MagicMock()  # type: ignore[attr-defined]
    engine.api = MagicMock(api_version="1.44")  # type: ignore[attr-defined]
    engine.api.get.return_value.json.return_value = {}  # type: ignore[attr-defined]
    driver = DockerSandboxDriver(client=engine)  # type: ignore[arg-type]
    orphan, just_done = (
        MagicMock(attrs={"Created": time.strftime("%Y-%m-%dT%H:%M:%S.0Z", time.gmtime(created))})
        for created in (time.time() - 3600, time.time() - 5)
    )
    engine.containers.list.side_effect = lambda *, filters, **_: (
        [orphan, just_done] if filters.get("status") == "exited" else []
    )

    await driver.reconcile_inactivity()

    orphan.remove.assert_called_once()
    just_done.remove.assert_not_called()
