"""Which pod, volume and network policy belong to which session on Kubernetes, sessions with
long ids and objects made by an earlier release (shortened name, no id annotation) included."""

from __future__ import annotations

import re
import time
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from agent_core.subagent_worktree import child_sandbox_id
from kubernetes_asyncio import client
from kubernetes_asyncio.client.rest import ApiException
from sandbox_driver import k8s_driver
from sandbox_driver.k8s_driver import K8sSandboxDriver

from specifications.interfaces.sandbox import SandboxStatus, WorkspaceSnapshot, WorkspaceSpec
from tests.harness.k8s_harness import FakeK8sHarness

# As missions name them: the repository's path fills the first 51 characters, a digest the rest.
_PATH = "mdeadbeef_acme_platform_payments_gateway_and_ledger"
LONG, ALIKE = f"{_PATH}_0a1b2c3d4e5f", f"{_PATH}_f5e4d3c2b1a0"
CHAT = "google_chat_spaces_AAAAbbbb_threads_x_"

# What names were before, for ids they did not cut.
ORDINARY = {
    "session_0a1b2c3d4e": "session-0a1b2c3d4e",
    "slack_C0123ABCDEF_1700000000_123456": "slack-c0123abcdef-1700000000-123456",
    "gh_acme_shop_42": "gh-acme-shop-42",
    "mattermost_dm-ada_xyz.1": "mattermost-dm-ada-xyz-1",
    "session_0a1b2c3d4e--sub_0a1b2c3d": "session-0a1b2c3d4e--sub-0a1b2c3d",
}


def _spec(session_id: str, **extra: Any) -> WorkspaceSpec:
    return WorkspaceSpec(session_id, "org", "user", container_image="img", **extra)


@pytest.fixture
def cluster() -> Iterator[FakeK8sHarness]:
    harness = FakeK8sHarness()
    yield harness
    harness.cleanup()


def _driver(cluster: FakeK8sHarness) -> K8sSandboxDriver:
    """An API process that has just started: it knows no session."""
    core_v1, ws = cluster.create_mock_apis()
    driver = K8sSandboxDriver(namespace="ns", core_v1_api=core_v1, ws_core_v1_api=ws)
    networking = MagicMock()
    networking.read_namespaced_network_policy = AsyncMock(side_effect=ApiException(status=404))
    networking.delete_namespaced_network_policy = AsyncMock()
    networking.create_namespaced_network_policy = AsyncMock()
    driver._networking = AsyncMock(return_value=networking)  # type: ignore[method-assign]
    return driver


async def _made_by_an_earlier_release(cluster: FakeK8sHarness, session_id: str) -> tuple[str, str]:
    """Its running pod and its claim: the id cut to 50 characters, and to 63 in the label."""
    name = re.sub(r"[^a-z0-9-]", "-", session_id.lower()).strip("-")[:50]
    label = session_id.strip("-._")[:63]
    labels = {"agent.session.id": label, "app.kubernetes.io/managed-by": "majordome"}
    claim = client.V1PersistentVolumeClaim(
        metadata=client.V1ObjectMeta(name=f"pvc-session-{name}", labels=dict(labels)),
        spec=client.V1PersistentVolumeClaimSpec(access_modes=["ReadWriteOnce"]),
    )
    pod = client.V1Pod(
        metadata=client.V1ObjectMeta(name=f"pod-session-{name}", labels=dict(labels)),
        spec=client.V1PodSpec(containers=[]),
    )
    await cluster.create_namespaced_persistent_volume_claim("ns", claim)
    await cluster.create_namespaced_pod("ns", pod)
    return pod.metadata.name, claim.metadata.name


def _mounted(pod: Any) -> str:
    return str(pod.spec.volumes[0].persistent_volume_claim.claim_name)


async def test_sessions_whose_long_ids_start_alike_share_nothing(cluster: FakeK8sHarness) -> None:
    driver = _driver(cluster)
    subagents = [child_sandbox_id(LONG, f"sub_0a1b2c3{n}") for n in range(2)]
    for session_id in (LONG, ALIKE, *subagents):
        await driver.ensure_workspace(_spec(session_id))
        await driver.start_sandbox(session_id)

    assert len(cluster.pvcs) == len(cluster.pods) == 4
    assert len({_mounted(pod) for pod in cluster.pods.values()}) == 4
    for name in (*cluster.pvcs, *cluster.pods):
        assert re.fullmatch(r"[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?", name), name

    for session_id in (ALIKE, *subagents):
        await driver.destroy_workspace(session_id)
    assert await _driver(cluster).get_status(LONG) == SandboxStatus.RUNNING
    assert len(cluster.pvcs) == len(cluster.pods) == 1


async def test_names_that_lost_nothing_stay_as_they_were(cluster: FakeK8sHarness) -> None:
    driver = _driver(cluster)
    for session_id, name in ORDINARY.items():
        await driver.start_sandbox(session_id)
        assert f"pvc-session-{name}" in cluster.pvcs
        assert f"pod-session-{name}" in cluster.pods
    assert len(cluster.pvcs) == len(cluster.pods) == len(ORDINARY)


@pytest.mark.parametrize("session_id", [LONG, CHAT, "session_0a1b2c3d4e"])
async def test_a_session_of_an_earlier_release_keeps_its_sandbox_and_workspace(
    cluster: FakeK8sHarness, session_id: str
) -> None:
    pod, claim = await _made_by_an_earlier_release(cluster, session_id)
    driver = _driver(cluster)

    assert await driver.get_status(session_id) == SandboxStatus.RUNNING
    await driver.start_sandbox(session_id)
    assert (list(cluster.pods), list(cluster.pvcs)) == ([pod], [claim]), "neither is replaced"

    # The other session that used to land on the same objects now has its own.
    await driver.start_sandbox(ALIKE)
    await driver.destroy_workspace(ALIKE)
    assert (list(cluster.pods), list(cluster.pvcs)) == ([pod], [claim])

    await driver.hibernate_sandbox(session_id)
    assert not cluster.pods
    await driver.start_sandbox(session_id)
    assert [_mounted(p) for p in cluster.pods.values()] == [claim]

    await driver.destroy_workspace(session_id)
    assert not cluster.pods
    assert not cluster.pvcs


@pytest.mark.parametrize("session_id", [LONG, CHAT])
async def test_after_a_restart_a_session_known_by_a_cut_label_is_paused_on_its_own_activity(
    cluster: FakeK8sHarness, session_id: str
) -> None:
    await _made_by_an_earlier_release(cluster, session_id)
    driver = _driver(cluster)
    await driver.adopt_existing_sandboxes()
    now = time.time()
    # Half an hour later: the reaper last saw the pod, the session worked a moment ago.
    driver._last_activity = {known: now - 1900 for known in driver._last_activity}

    assert await driver.pause_inactive_sandboxes(1800, None, {session_id: now - 5}) == []
    assert await driver.get_status(session_id) == SandboxStatus.RUNNING

    assert await driver.pause_inactive_sandboxes(1800, None, {session_id: now - 1850}) == [
        session_id
    ]
    assert not cluster.pods


@pytest.mark.parametrize("session_id", [LONG, CHAT])
async def test_the_purge_after_a_restart_knows_a_used_session_by_its_whole_id(
    cluster: FakeK8sHarness, session_id: str
) -> None:
    _, claim = await _made_by_an_earlier_release(cluster, session_id)
    await _driver(cluster).start_sandbox(session_id)
    await _driver(cluster).hibernate_sandbox(session_id)
    driver = _driver(cluster)
    await driver.adopt_existing_sandboxes()
    driver._last_activity = {known: 0.0 for known in driver._last_activity}
    asked: list[str] = []

    async def is_live(session_ids: Any) -> set[str]:
        asked.extend(session_ids)
        return {session_id} & set(session_ids)

    assert await driver.cleanup_inactive_sandboxes(60, is_live) == []
    assert asked == [session_id]
    assert list(cluster.pvcs) == [claim]


@pytest.mark.parametrize(("owner", "deleted"), [(LONG, 1), (ALIKE, 0)])
async def test_the_policy_of_an_earlier_release_does_not_add_to_the_new_one(
    cluster: FakeK8sHarness, owner: str, deleted: int
) -> None:
    driver = _driver(cluster)
    networking = await driver._networking()
    earlier = SimpleNamespace(metadata=client.V1ObjectMeta(labels={"agent.session.id": owner[:63]}))
    networking.read_namespaced_network_policy = AsyncMock(return_value=earlier)

    await driver._apply_egress_policy(_spec(LONG, egress_allowlist=["203.0.113.7"]))

    assert networking.delete_namespaced_network_policy.await_count == deleted


async def test_a_restore_takes_over_from_one_whose_process_died(
    cluster: FakeK8sHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Its pod still runs and keeps the half-made volume from going for a quarter of an hour."""
    driver = _driver(cluster)
    driver._require_snapshot = AsyncMock()  # type: ignore[method-assign]
    await driver.ensure_workspace(_spec("s1"))
    current = cluster.pvcs["pvc-session-s1"]
    current.metadata.uid = "uid-0"
    snapshot = WorkspaceSnapshot("snap_1", "s1", "before", 0, "vs-1", "k8s", 0)
    abandoned = driver._restored_claim("s1", _spec("s1"), current, 1, snapshot)
    abandoned.metadata.uid = "uid-1"
    abandoned.metadata.creation_timestamp = datetime.now(UTC) - timedelta(seconds=500)
    cluster.pvcs[abandoned.metadata.name] = abandoned
    monkeypatch.setattr(driver, "_wait_for_volume_pod", AsyncMock())
    monkeypatch.setattr(driver, "_delete_pod_quietly", AsyncMock())
    async with driver._volume_pod(_spec("s1"), [(abandoned.metadata.name, False)]):
        pass
    monkeypatch.undo()
    (orphan,) = cluster.pods
    really_delete = cluster.delete_namespaced_persistent_volume_claim

    async def delete(name: str, namespace: str, body: Any = None) -> None:
        used = {_mounted(pod) for pod in cluster.pods.values()}
        if name in used:
            cluster.pvcs[name].metadata.deletion_timestamp = datetime.now(UTC)
        else:
            await really_delete(name, namespace)

    async def create(namespace: str, body: Any) -> Any:
        body.metadata.uid = "uid-2"
        return await cluster.create_namespaced_persistent_volume_claim(namespace, body)

    async def delete_pod(name: str, namespace: str, grace_period_seconds: int = 0) -> None:
        mounted = _mounted(cluster.pods[name]) if name in cluster.pods else ""
        await cluster.delete_namespaced_pod(name, namespace)
        if mounted in cluster.pvcs and cluster.pvcs[mounted].metadata.deletion_timestamp:
            await really_delete(mounted, namespace)

    core_v1, _ = await driver._ensure_clients()
    core_v1.delete_namespaced_persistent_volume_claim = delete  # type: ignore[method-assign]
    core_v1.create_namespaced_persistent_volume_claim = create  # type: ignore[method-assign]
    core_v1.delete_namespaced_pod = delete_pod  # type: ignore[method-assign]
    monkeypatch.setattr(k8s_driver, "CLAIM_REMOVAL_SECONDS", 3)

    await driver.restore_workspace("s1", snapshot)

    assert orphan not in cluster.pods
    assert list(cluster.pvcs) == ["pvc-session-s1-r1"]
    assert cluster.pvcs["pvc-session-s1-r1"].metadata.uid == "uid-2"


async def test_the_sweep_removes_volume_pods_that_ended_and_leaves_those_at_work(
    cluster: FakeK8sHarness,
) -> None:
    driver = _driver(cluster)
    for name, phase in (("ended", "Failed"), ("at-work", "Running")):
        labels = {k8s_driver.VOLUME_POD_LABEL: "true"}
        pod = client.V1Pod(
            metadata=client.V1ObjectMeta(name=name, labels=labels),
            spec=client.V1PodSpec(containers=[]),
        )
        await cluster.create_namespaced_pod("ns", pod)
        pod.status.phase = phase

    await driver.reconcile_inactivity()

    assert list(cluster.pods) == ["at-work"]
