"""Limits of a cluster: a full quota is explained, a silent API server does not hold a session,
and a sandbox that fills its node's disk ends alone."""

from __future__ import annotations

import asyncio
import json
import shutil
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
import yaml
from kubernetes_asyncio import client
from kubernetes_asyncio.client.rest import ApiException
from sandbox_driver import k8s_api
from sandbox_driver.exceptions import SandboxError
from sandbox_driver.k8s_driver import K8sSandboxDriver, _death_in

from specifications.interfaces.sandbox import WorkspaceSpec

REPO_ROOT = Path(__file__).resolve().parents[2]


def _spec() -> WorkspaceSpec:
    return WorkspaceSpec("s1", "o", "u", "img:1")


def _driver(core_v1: Any) -> K8sSandboxDriver:
    driver = K8sSandboxDriver(namespace="ns", core_v1_api=core_v1, ws_core_v1_api=MagicMock())
    networking = MagicMock()
    networking.delete_namespaced_network_policy = AsyncMock()
    driver._networking_v1 = networking
    return driver


def _cluster(**refusals: str) -> Any:
    """An empty cluster that refuses to create what ``refusals`` names, for the reason given."""

    def create(kind: str) -> AsyncMock:
        async def answer(**_: Any) -> None:
            if kind in refusals:
                err = ApiException(status=403, reason="Forbidden")
                err.body = json.dumps({"message": refusals[kind]})
                raise err

        return AsyncMock(side_effect=answer)

    missing = AsyncMock(side_effect=ApiException(status=404))
    return SimpleNamespace(
        read_namespaced_pod=missing,
        read_namespaced_persistent_volume_claim=missing,
        list_namespaced_persistent_volume_claim=AsyncMock(return_value=SimpleNamespace(items=[])),
        create_namespaced_persistent_volume_claim=create("volume"),
        create_namespaced_pod=create("pod"),
        delete_namespaced_persistent_volume_claim=AsyncMock(),
    )


@pytest.mark.parametrize(
    ("refused", "message", "said"),
    [
        (
            "volume",
            'persistentvolumeclaims "pvc-s1" is forbidden: exceeded quota: sandbox-quota, '
            "requested: requests.storage=30Gi, used: requests.storage=480Gi, "
            "limited: requests.storage=500Gi",
            "limit of workspace storage (500Gi at most)",
        ),
        (
            "volume",
            "exceeded quota: sandbox-quota, requested: persistentvolumeclaims=1,"
            "requests.storage=30Gi, used: persistentvolumeclaims=200,requests.storage=6000Gi, "
            "limited: persistentvolumeclaims=200,requests.storage=6000Gi",
            "workspace volumes (200 at most) and workspace storage (6000Gi at most)",
        ),
        (
            "pod",
            "exceeded quota: sandbox-quota, requested: pods=1, used: pods=50, limited: pods=50",
            "limit of sandboxes running at once (50 at most)",
        ),
    ],
)
async def test_a_full_quota_is_explained_and_costs_no_workspace(
    refused: str, message: str, said: str
) -> None:
    core_v1 = _cluster(**{refused: message})
    with pytest.raises(SandboxError) as caught:
        await _driver(core_v1).start_sandbox("s1")
    assert said in str(caught.value) and "sandbox.quota" in str(caught.value)
    assert "Forbidden" not in str(caught.value)
    core_v1.delete_namespaced_persistent_volume_claim.assert_not_awaited()


async def test_another_refusal_is_not_taken_for_a_full_quota() -> None:
    with pytest.raises(SandboxError, match="violates PodSecurity"):
        await _driver(_cluster(pod="violates PodSecurity")).start_sandbox("s1")


async def test_an_api_server_that_never_answers_ends_the_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(k8s_api, "REQUEST_TIMEOUT_SECONDS", 0.3)
    silent = asyncio.Event()

    async def accept(_reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        await silent.wait()
        writer.close()

    async def configured() -> None:
        host, port = server.sockets[0].getsockname()[:2]
        client.Configuration.set_default(client.Configuration(host=f"http://{host}:{port}"))

    monkeypatch.setattr(client.Configuration, "_default", None)
    monkeypatch.setattr("kubernetes_asyncio.config.load_incluster_config", lambda: None)
    async with await asyncio.start_server(accept, "127.0.0.1", 0) as server:
        await configured()
        driver = K8sSandboxDriver(namespace="ns")
        started = time.monotonic()
        try:
            with pytest.raises(SandboxError, match="did not answer in time"):
                await driver.ensure_workspace(_spec())
            # The session's lock went with the call.
            with pytest.raises(SandboxError, match="did not answer in time"):
                await driver.hibernate_sandbox("s1")
            assert time.monotonic() - started < 5
        finally:
            silent.set()
            core_v1, ws = await driver._ensure_clients()
            await core_v1.api_client.close()
            await ws.api_client.close()


@pytest.mark.parametrize(
    ("limit", "limits", "requests"),
    [
        (None, "10Gi", "512Mi"),
        ("40Gi", "40Gi", "512Mi"),
        ("0", None, "512Mi"),
    ],
)
async def test_a_pod_may_fill_only_its_share_of_the_node(
    monkeypatch: pytest.MonkeyPatch, limit: str | None, limits: str | None, requests: str
) -> None:
    monkeypatch.delenv("SANDBOX_EPHEMERAL_STORAGE_LIMIT", raising=False)
    if limit is not None:
        monkeypatch.setenv("SANDBOX_EPHEMERAL_STORAGE_LIMIT", limit)
    sizes = _driver(_cluster())._build_pod(_spec(), "p", None).spec.containers[0].resources
    assert sizes.limits.get("ephemeral-storage") == limits
    assert sizes.requests.get("ephemeral-storage") == requests


@pytest.mark.parametrize(
    ("message", "death"),
    [
        ("Pod ephemeral local storage usage exceeds the total limit of containers 10Gi.", "disk"),
        ('Container sandbox exceeded its local ephemeral storage limit "10Gi".', "disk"),
        (
            "The node was low on resource: ephemeral-storage. Container sandbox was using 1Gi, "
            "which exceeds its request of 512Mi.",
            "evicted",
        ),
        ("The node was low on resource: memory.", "evicted"),
    ],
)
def test_the_agent_is_told_when_it_filled_its_own_disk(message: str, death: str) -> None:
    ended = client.V1ContainerStatus(
        name="sandbox", image="i", image_id="", ready=False, restart_count=0,
        state=client.V1ContainerState(
            terminated=client.V1ContainerStateTerminated(exit_code=137, reason="Error")
        ),
    )  # fmt: skip
    pod = client.V1Pod(
        metadata=client.V1ObjectMeta(name="p"),
        status=client.V1PodStatus(
            phase="Failed", reason="Evicted", message=message, container_statuses=[ended]
        ),
    )
    assert _death_in(pod) == death


@pytest.mark.skipif(shutil.which("helm") is None, reason="helm not installed")
@pytest.mark.parametrize(
    ("options", "quota", "limit"),
    [
        ((), {"pods": "50", "persistentvolumeclaims": "200", "requests.storage": "6000Gi"}, "10Gi"),
        # An installation that raised its pods keeps at least that many volumes.
        (("sandbox.quota.pods=500",), {"persistentvolumeclaims": "2000"}, "10Gi"),
        (
            ("sandbox.quota.volumes=30", "sandbox.ephemeralStorage.limit=0"),
            {"persistentvolumeclaims": "30"},
            "0",
        ),
    ],
)
def test_the_chart_leaves_room_for_sleeping_workspaces(
    options: tuple[str, ...], quota: dict[str, str], limit: str
) -> None:
    chart = "deploy/helm/platform"
    command = ["helm", "template", "t", chart, "-f", f"{chart}/ci/values.yaml"]
    for option in options:
        command += ["--set", option]
    rendered = subprocess.run(command, cwd=REPO_ROOT, capture_output=True, text=True, check=True)
    objects = [o for o in yaml.safe_load_all(rendered.stdout) if o]
    hard = next(o for o in objects if o["kind"] == "ResourceQuota")["spec"]["hard"]
    assert {key: hard[key] for key in quota} == quota
    settings = next(
        o["data"]
        for o in objects
        if o["kind"] == "ConfigMap" and "K8S_SANDBOX_NAMESPACE" in o.get("data", {})
    )
    assert settings["SANDBOX_EPHEMERAL_STORAGE_LIMIT"] == limit
