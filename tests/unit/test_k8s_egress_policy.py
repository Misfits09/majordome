"""Organization egress restrictions are enforced per sandbox on Kubernetes."""

from __future__ import annotations

import json
import shutil
import socket
import subprocess
from dataclasses import replace
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest
import yaml
from kubernetes_asyncio.client.exceptions import ApiException
from sandbox_driver import egress
from sandbox_driver.egress import (
    EGRESS_LABEL,
    EGRESS_RESTRICTED,
    build_egress_policy,
    resolve_destinations,
)
from sandbox_driver.exceptions import SandboxError
from sandbox_driver.k8s_driver import NETWORK_ANNOTATION, K8sSandboxDriver
from sandbox_driver.network_rules import ALLOWED_INTERNAL_ENV, blocked_ranges
from sandbox_driver.sandbox_use import SandboxUse

from specifications.interfaces.sandbox import ResourceLimits, WorkspaceSpec

REPO_ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def nothing_runs(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every sandbox answers that nothing runs in it."""
    monkeypatch.setattr(
        "sandbox_driver.replacement.sandbox_use", AsyncMock(return_value=SandboxUse())
    )


def _spec(allowlist: list[str] | None = None) -> WorkspaceSpec:
    return WorkspaceSpec(
        session_id="sess_egress",
        tenant_org_id="org_a",
        tenant_user_id="user_a",
        container_image="python:3.12-slim",
        resources=ResourceLimits(),
        egress_allowlist=allowlist or [],
    )


def _driver(spec: WorkspaceSpec) -> tuple[K8sSandboxDriver, MagicMock, MagicMock]:
    core_v1 = MagicMock()
    core_v1.api_client = MagicMock()
    core_v1.list_namespaced_persistent_volume_claim = AsyncMock(return_value=MagicMock(items=[]))
    for name in (
        "read_namespaced_persistent_volume_claim",
        "create_namespaced_persistent_volume_claim",
        "patch_namespaced_persistent_volume_claim",
        "read_namespaced_pod",
        "create_namespaced_pod",
        "delete_namespaced_pod",
        "delete_namespaced_persistent_volume_claim",
    ):
        setattr(core_v1, name, AsyncMock())
    core_v1.read_namespaced_persistent_volume_claim.return_value = MagicMock()
    running = MagicMock()
    running.status.phase = "Running"
    running.spec.node_name = "node-1"
    core_v1.read_namespaced_pod.side_effect = [ApiException(status=404), running]
    networking = MagicMock()
    networking.create_namespaced_network_policy = AsyncMock()
    networking.replace_namespaced_network_policy = AsyncMock()
    networking.delete_namespaced_network_policy = AsyncMock()
    driver = K8sSandboxDriver(
        namespace="agent-sandboxes",
        core_v1_api=core_v1,
        ws_core_v1_api=MagicMock(),
        networking_v1_api=networking,
    )
    driver._specs[spec.session_id] = spec
    return driver, core_v1, networking


@pytest.mark.asyncio
async def test_networks_and_addresses_pass_through_and_hosts_are_resolved(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def getaddrinfo(host: str, port: object, **_: object) -> list[tuple]:
        assert host == "pypi.example"
        return [
            (2, 1, 6, "", ("151.101.0.223", 0)),
            (10, 1, 6, "", ("2a04:4e42::223%eth0", 0, 0, 0)),
        ]

    loop = __import__("asyncio").get_running_loop()
    monkeypatch.setattr(loop, "getaddrinfo", getaddrinfo)

    cidrs = await resolve_destinations(["10.20.0.0/16", "203.0.113.7", "pypi.example", "  "])

    assert cidrs == sorted(
        {"10.20.0.0/16", "203.0.113.7/32", "151.101.0.223/32", "2a04:4e42::223/128"}
    )


@pytest.mark.asyncio
async def test_an_unresolvable_host_stays_blocked(monkeypatch: pytest.MonkeyPatch) -> None:
    async def failing(host: str, port: object, **_: object) -> list[tuple]:
        raise socket.gaierror("no such host")

    monkeypatch.setattr(__import__("asyncio").get_running_loop(), "getaddrinfo", failing)

    assert await resolve_destinations(["typo.example"]) == []


def test_the_policy_allows_dns_and_the_listed_destinations_only() -> None:
    policy = build_egress_policy(
        name="np-session-x",
        namespace="agent-sandboxes",
        session_label="sess-x",
        cidrs=["93.184.216.0/24", "1.2.3.4/32"],
        labels={"a": "b"},
        blocked=blocked_ranges(),
    )

    assert policy.spec.pod_selector.match_labels == {"agent.session.id": "sess-x"}
    assert policy.spec.policy_types == ["Egress"]
    dns, destinations = policy.spec.egress
    assert {(p.protocol, p.port) for p in dns.ports} == {("UDP", 53), ("TCP", 53)}
    cluster, node_local, cloud_dns = dns.to  # never "any address" on port 53
    assert cluster.pod_selector.match_labels == {"k8s-app": "kube-dns"}
    assert cluster.namespace_selector.match_labels == {"kubernetes.io/metadata.name": "kube-system"}
    assert node_local.ip_block.cidr == "169.254.20.10/32"
    # GKE's Cloud DNS answers on the metadata address: DNS only, its HTTP service stays closed.
    assert cloud_dns.ip_block.cidr == "169.254.169.254/32"
    assert [peer.ip_block.cidr for peer in destinations.to] == ["93.184.216.0/24", "1.2.3.4/32"]


def test_an_empty_allowlist_after_resolution_means_dns_only() -> None:
    policy = build_egress_policy(
        name="n", namespace="ns", session_label="s", cidrs=[], labels={}, blocked=[]
    )

    assert len(policy.spec.egress) == 1


def test_operators_name_their_own_resolver(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(egress.DNS_PEERS_ENV, '[{"ipBlock": {"cidr": "10.96.0.10/32"}}]')
    policy = build_egress_policy(
        name="n", namespace="ns", session_label="s", cidrs=[], labels={}, blocked=[]
    )

    assert [peer.ip_block.cidr for peer in policy.spec.egress[0].to] == ["10.96.0.10/32"]


@pytest.mark.asyncio
async def test_a_restricted_sandbox_gets_its_policy_before_its_pod_and_a_label() -> None:
    spec = _spec(["93.184.215.0/24"])
    driver, core_v1, networking = _driver(spec)
    order: list[str] = []
    networking.create_namespaced_network_policy.side_effect = lambda **_: order.append("policy")
    core_v1.create_namespaced_pod.side_effect = lambda **_: order.append("pod")

    await driver.start_sandbox(spec.session_id)

    assert order == ["policy", "pod"], "the pod must never run unrestricted, even briefly"
    pod = core_v1.create_namespaced_pod.call_args.kwargs["body"]
    assert pod.metadata.labels[EGRESS_LABEL] == "restricted"
    policy = networking.create_namespaced_network_policy.call_args.kwargs["body"]
    assert policy.metadata.name == "np-session-sess-egress"
    assert policy.spec.egress[1].to[0].ip_block.cidr == "93.184.215.0/24"


@pytest.mark.asyncio
async def test_an_unrestricted_sandbox_gets_no_policy_and_no_label() -> None:
    spec = _spec()
    driver, core_v1, networking = _driver(spec)

    await driver.start_sandbox(spec.session_id)

    networking.create_namespaced_network_policy.assert_not_called()
    pod = core_v1.create_namespaced_pod.call_args.kwargs["body"]
    assert EGRESS_LABEL not in pod.metadata.labels


@pytest.mark.asyncio
async def test_an_existing_policy_is_replaced_not_duplicated() -> None:
    spec = _spec(["93.184.215.0/24"])
    driver, _, networking = _driver(spec)
    networking.create_namespaced_network_policy.side_effect = ApiException(status=409)

    await driver.start_sandbox(spec.session_id)

    networking.replace_namespaced_network_policy.assert_awaited_once()


@pytest.mark.asyncio
async def test_a_policy_failure_stops_the_sandbox_from_starting() -> None:
    spec = _spec(["93.184.215.0/24"])
    driver, core_v1, networking = _driver(spec)
    networking.create_namespaced_network_policy.side_effect = ApiException(status=403)

    with pytest.raises(Exception, match="egress policy"):
        await driver.start_sandbox(spec.session_id)

    core_v1.create_namespaced_pod.assert_not_called()


@pytest.mark.asyncio
async def test_destroying_a_sandbox_removes_its_policy_and_tolerates_absence() -> None:
    spec = _spec(["93.184.215.0/24"])
    driver, _, networking = _driver(spec)

    await driver.destroy_workspace(spec.session_id)
    networking.delete_namespaced_network_policy.assert_awaited_once_with(
        name="np-session-sess-egress", namespace="agent-sandboxes"
    )

    networking.delete_namespaced_network_policy.side_effect = ApiException(status=404)
    await driver.destroy_workspace(spec.session_id)  # no raise


@pytest.mark.skipif(shutil.which("helm") is None, reason="helm not installed")
def test_the_chart_keeps_restricted_sandboxes_out_of_the_internet_policy() -> None:
    rendered = subprocess.run(
        [
            "helm",
            "template",
            "t",
            "deploy/helm/platform",
            "-f",
            "deploy/helm/platform/ci/values.yaml",
        ],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    policies = {
        doc["metadata"]["name"]: doc
        for doc in yaml.safe_load_all(rendered)
        if doc and doc.get("kind") == "NetworkPolicy"
    }

    selector = policies["sandbox-default-egress"]["spec"]["podSelector"]["matchExpressions"][0]
    assert (selector["key"], selector["operator"], selector["values"]) == (
        egress.EGRESS_LABEL,
        "NotIn",
        ["restricted"],
    )
    ingress = policies["sandbox-network-policy"]["spec"]
    assert ingress["policyTypes"] == ["Ingress"] and ingress["ingress"] == []
    role = next(
        doc
        for doc in yaml.safe_load_all(rendered)
        if doc and doc.get("kind") == "Role" and "sandbox-controller" in doc["metadata"]["name"]
    )
    assert any("networkpolicies" in rule["resources"] for rule in role["rules"])


@pytest.mark.asyncio
async def test_blocking_internal_ranges_alone_allows_the_internet_but_not_private_networks() -> (
    None
):
    spec = _spec()
    spec.block_internal_subnets = True
    driver, core_v1, networking = _driver(spec)

    await driver.start_sandbox(spec.session_id)

    policy = networking.create_namespaced_network_policy.call_args.kwargs["body"]
    block = policy.spec.egress[1].to[0].ip_block
    assert block.cidr == "0.0.0.0/0"
    assert {"169.254.0.0/16", "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "100.64.0.0/10"} <= (
        set(block._except)
    )
    pod = core_v1.create_namespaced_pod.call_args.kwargs["body"]
    assert pod.metadata.labels[EGRESS_LABEL] == "restricted"


def _allowed(networking: MagicMock) -> list[tuple[str, list[str]]]:
    policy = networking.create_namespaced_network_policy.call_args.kwargs["body"]
    return [
        (peer.ip_block.cidr, peer.ip_block._except or [])
        for rule in policy.spec.egress[1:]
        for peer in rule.to
    ]


HOSTILE_LIST = [
    "10.0.0.0/8",
    "169.254.169.254/32",
    "0.0.0.0/0",
    "fd00::/8",
    "::/0",
    "metadata.test",
    "public.test",
]


@pytest.mark.asyncio
async def test_an_organizations_list_never_lifts_the_block_on_internal_ranges(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def resolve(entries: list[str]) -> dict[str, list[str]]:
        return {"metadata.test": ["169.254.169.254"], "public.test": ["93.184.216.34"]}

    monkeypatch.setattr("sandbox_driver.k8s_driver.resolve_hosts", resolve)
    spec = _spec(HOSTILE_LIST)
    driver, core_v1, networking = _driver(spec)

    await driver.start_sandbox(spec.session_id)

    allowed = _allowed(networking)
    cidrs = [cidr for cidr, _ in allowed]
    assert not {"10.0.0.0/8", "169.254.169.254/32", "fd00::/8"} & set(cidrs)
    holes = dict(allowed)
    assert {"10.0.0.0/8", "169.254.0.0/16", "172.16.0.0/12"} <= set(holes["0.0.0.0/0"])
    assert {"fc00::/7", "fe80::/10"} <= set(holes["::/0"])
    # The pod is told the very address the policy allows, and nothing for a blocked name.
    pod = core_v1.create_namespaced_pod.call_args.kwargs["body"]
    assert [(a.ip, a.hostnames) for a in pod.spec.host_aliases] == [
        ("93.184.216.34", ["public.test"])
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("org_blocks", [False, True])
async def test_only_the_operator_opens_an_internal_range(
    org_blocks: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(ALLOWED_INTERNAL_ENV, "10.50.0.0/16")
    spec = _spec(["10.50.1.0/24", "10.60.0.0/16"])
    spec.block_internal_subnets = org_blocks
    driver, _, networking = _driver(spec)

    await driver.start_sandbox(spec.session_id)

    cidrs = [cidr for cidr, _ in _allowed(networking)]
    assert cidrs == ([] if org_blocks else ["10.50.1.0/24"])


@pytest.mark.usefixtures("nothing_runs")
@pytest.mark.asyncio
async def test_a_running_pod_started_under_another_policy_is_replaced() -> None:
    spec = _spec(["93.184.215.0/24", "93.184.216.0/24"])
    driver, core_v1, _ = _driver(spec)
    stale = MagicMock()
    stale.status.phase, stale.status.reason = "Running", None
    stale.metadata.deletion_timestamp = None
    stale.metadata.annotations = {}  # a pod from before its policy was recorded
    fresh = MagicMock()
    fresh.status.phase = "Running"
    core_v1.read_namespaced_pod.side_effect = [stale, fresh]

    await driver.start_sandbox(spec.session_id)

    core_v1.delete_namespaced_pod.assert_awaited_once()
    created = core_v1.create_namespaced_pod.call_args.kwargs["body"]
    assert created.metadata.annotations[NETWORK_ANNOTATION]

    stale.metadata.annotations = created.metadata.annotations
    core_v1.read_namespaced_pod.side_effect = [stale]
    await driver.start_sandbox(spec.session_id)
    core_v1.delete_namespaced_pod.assert_awaited_once()  # the same policy keeps the pod


@pytest.mark.asyncio
async def test_a_sandbox_no_longer_restricted_loses_its_old_policy() -> None:
    spec = _spec()
    driver, _, networking = _driver(spec)

    await driver.start_sandbox(spec.session_id)

    networking.delete_namespaced_network_policy.assert_awaited_once()


@pytest.mark.skipif(shutil.which("helm") is None, reason="helm not installed")
def test_the_chart_pins_dns_and_opens_only_what_the_operator_names() -> None:
    def render(*values: str) -> tuple[dict[str, dict], str]:
        rendered = subprocess.run(
            ["helm", "template", "t", "deploy/helm/platform", "-f"]
            + ["deploy/helm/platform/ci/values.yaml"]
            + [arg for value in values for arg in ("--set", value)],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            check=True,
        ).stdout
        docs = [d for d in yaml.safe_load_all(rendered) if d]
        policies = {d["metadata"]["name"]: d for d in docs if d["kind"] == "NetworkPolicy"}
        env = next(
            d["data"]
            for d in docs
            if d["kind"] == "ConfigMap" and "MAJORDOME_GIT_GATEWAY_URL" in d.get("data", {})
        )
        return policies, env

    def dns_rules(policies: dict[str, dict]) -> dict[str, list]:
        return {
            name: rule.get("to")
            for name, policy in policies.items()
            for rule in policy["spec"].get("egress", [])
            if any(p.get("port") == 53 for p in rule.get("ports", []))
        }

    policies, env = render()
    default = list(egress.DEFAULT_DNS_PEERS)
    pinned = dns_rules(policies)
    assert {"sandbox-default-egress", "t-majordome-mcp-runner"} <= set(pinned)
    assert all(peers == default for peers in pinned.values()), pinned
    assert json.loads(env[egress.DNS_PEERS_ENV]) == default
    # What `helm upgrade --reuse-values` gives from a release that had no such value.
    reused, env_reused = render("clusterDns=null")
    assert (dns_rules(reused), env_reused) == (pinned, env)

    named, env_named = render("clusterDns[0].ipBlock.cidr=10.0.0.53/32")
    own = [{"ipBlock": {"cidr": "10.0.0.53/32"}}]
    assert all(peers == own for peers in dns_rules(named).values())
    assert json.loads(env_named[egress.DNS_PEERS_ENV]) == own

    assert env[ALLOWED_INTERNAL_ENV] == ""
    everywhere = policies["sandbox-default-egress"]["spec"]["egress"][-1]["to"][0]["ipBlock"]
    # The namespace policy and the per-sandbox ones close the same ranges.
    assert set(everywhere["except"]) == {str(n) for n in blocked_ranges() if n.version == 4}

    opened, env = render("sandbox.networkPolicy.allowedInternalCidrs={10.50.0.0/16}")
    assert env[ALLOWED_INTERNAL_ENV] == "10.50.0.0/16"
    assert {"to": [{"ipBlock": {"cidr": "10.50.0.0/16"}}]} in (
        opened["sandbox-default-egress"]["spec"]["egress"]
    )

    _, env = render("sandbox.networkPolicy.blockInternalSubnets=false")
    assert "10.0.0.0/8" in env[ALLOWED_INTERNAL_ENV], "restricted sandboxes follow the switch"
    assert "169.254" not in env[ALLOWED_INTERNAL_ENV]


def test_a_restricted_sandbox_can_still_reach_the_platforms_git_gateway(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from sandbox_driver.egress import PlatformPeer

    monkeypatch.setenv("MAJORDOME_PLATFORM_NAMESPACE", "majordome")
    monkeypatch.setenv(
        "MAJORDOME_PLATFORM_POD_LABELS",
        "app.kubernetes.io/name=majordome-backend,app.kubernetes.io/instance=prod",
    )
    peer = PlatformPeer.from_env()
    assert peer is not None

    policy = build_egress_policy(
        name="n",
        namespace="ns",
        session_label="s",
        cidrs=[],
        labels={},
        blocked=blocked_ranges(),
        platform_peer=peer,
    )

    rule = policy.spec.egress[1]
    target = rule.to[0]
    assert target.namespace_selector.match_labels == {"kubernetes.io/metadata.name": "majordome"}
    assert target.pod_selector.match_labels == {
        "app.kubernetes.io/name": "majordome-backend",
        "app.kubernetes.io/instance": "prod",
    }
    assert [(p.protocol, p.port) for p in rule.ports] == [("TCP", 8000)]
    assert target.ip_block is None, "the API pods only, never an address range"


def test_without_platform_settings_there_is_no_peer(monkeypatch: pytest.MonkeyPatch) -> None:
    from sandbox_driver.egress import PlatformPeer

    monkeypatch.delenv("MAJORDOME_PLATFORM_NAMESPACE", raising=False)
    assert PlatformPeer.from_env() is None


@pytest.mark.asyncio
async def test_listed_hosts_are_pinned_under_names_the_api_server_accepts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def resolved(entries: list[str]) -> dict[str, list[str]]:
        return {entry: ["93.184.216.34"] for entry in entries}

    monkeypatch.setattr("sandbox_driver.k8s_driver.resolve_hosts", resolved)
    spec = _spec(["GitHub.com", "github.com.", "my_mirror.example.com", "b\u00fccher.example"])
    driver, core_v1, _ = _driver(spec)

    await driver.start_sandbox(spec.session_id)

    pod = core_v1.create_namespaced_pod.call_args.kwargs["body"]
    assert [(alias.ip, alias.hostnames) for alias in pod.spec.host_aliases] == [
        ("93.184.216.34", ["github.com", "xn--bcher-kva.example"])
    ]


@pytest.mark.usefixtures("nothing_runs")
@pytest.mark.asyncio
async def test_a_running_pod_made_to_another_specification_is_replaced() -> None:
    spec = _spec()
    driver, core_v1, _ = _driver(spec)
    pod = MagicMock()
    pod.status.phase, pod.status.reason = "Running", None
    pod.metadata.deletion_timestamp = None
    pod.metadata.annotations = {}
    pod.spec.node_name = None
    core_v1.read_namespaced_pod.side_effect = [ApiException(status=404), pod]
    await driver.start_sandbox(spec.session_id)
    pod.metadata.annotations = core_v1.create_namespaced_pod.call_args.kwargs[
        "body"
    ].metadata.annotations

    core_v1.read_namespaced_pod.side_effect = [pod]
    await driver.start_sandbox(spec.session_id)
    core_v1.delete_namespaced_pod.assert_not_awaited()

    await driver.ensure_workspace(replace(spec, container_image="other:2"))
    fresh = MagicMock()
    fresh.status.phase = "Running"
    core_v1.read_namespaced_pod.side_effect = [pod, fresh]
    await driver.start_sandbox(spec.session_id)
    core_v1.delete_namespaced_pod.assert_awaited_once()


@pytest.mark.asyncio
async def test_a_pod_in_use_takes_new_rules_at_once_and_is_replaced_when_it_is_free(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    use = AsyncMock(return_value=SandboxUse(processes=True))
    monkeypatch.setattr("sandbox_driver.replacement.sandbox_use", use)
    spec = _spec()
    driver, core_v1, networking = _driver(spec)
    steps: list[str] = []
    networking.create_namespaced_network_policy.side_effect = lambda **_: steps.append("policy")
    core_v1.patch_namespaced_pod = AsyncMock(side_effect=lambda **_: steps.append("label"))
    networking.delete_namespaced_network_policy.side_effect = lambda **_: steps.append("deleted")
    pod = MagicMock()
    pod.status.phase, pod.status.reason = "Running", None
    pod.metadata.deletion_timestamp = None
    pod.spec.node_name = "node-1"
    core_v1.read_namespaced_pod.side_effect = [ApiException(status=404), pod]
    await driver.start_sandbox(spec.session_id)
    pod.metadata.annotations = core_v1.create_namespaced_pod.call_args.kwargs[
        "body"
    ].metadata.annotations
    core_v1.read_namespaced_pod.side_effect = None
    core_v1.read_namespaced_pod.return_value = pod
    steps.clear()

    # Stricter rules and another image: closed first, then taken out of the open policy.
    wanted = replace(spec, egress_allowlist=["93.184.216.0/24"], container_image="other:2")
    await driver.ensure_workspace(wanted)
    await driver.start_sandbox(spec.session_id)
    assert steps == ["policy", "label"]
    marks = core_v1.patch_namespaced_pod.call_args.kwargs["body"]["metadata"]
    assert marks["labels"] == {EGRESS_LABEL: EGRESS_RESTRICTED}
    core_v1.delete_namespaced_pod.assert_not_awaited()
    assert driver.pending_changes(spec.session_id) == {"specification"}
    pod.metadata.annotations = {**pod.metadata.annotations, **marks["annotations"]}

    await driver.start_sandbox(spec.session_id)
    notice = driver.take_restart_notice(spec.session_id)
    assert notice and "/workspace kept" in notice
    assert driver.take_restart_notice(spec.session_id) is None, "said once"

    await driver.ensure_workspace(replace(wanted, harness_tools="tools:1"))
    with pytest.raises(SandboxError, match="stop what runs there"):
        await driver.start_sandbox(spec.session_id)
    core_v1.delete_namespaced_pod.assert_not_awaited()

    # Open again while in use: labelled open before its own policy goes.
    steps.clear()
    await driver.ensure_workspace(replace(spec, container_image="other:2"))
    await driver.start_sandbox(spec.session_id)
    assert steps == ["label", "deleted"]
    core_v1.delete_namespaced_pod.assert_not_awaited()

    use.return_value = SandboxUse()
    await driver.start_sandbox(spec.session_id)
    core_v1.delete_namespaced_pod.assert_awaited_once()
    core_v1.delete_namespaced_persistent_volume_claim.assert_not_awaited()
    assert driver.pending_changes(spec.session_id) == frozenset()


@pytest.mark.asyncio
async def test_rules_that_cannot_be_applied_in_a_pod_in_use_are_an_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The agent does not go on in a sandbox more open than its organization allows."""
    monkeypatch.setattr(
        "sandbox_driver.replacement.sandbox_use", AsyncMock(return_value=SandboxUse(commands=True))
    )
    spec = _spec(["93.184.216.0/24"])
    driver, core_v1, _ = _driver(spec)
    pod = MagicMock()
    pod.status.phase, pod.status.reason = "Running", None
    pod.metadata.deletion_timestamp, pod.metadata.annotations = None, {}
    core_v1.read_namespaced_pod.side_effect = [pod]
    core_v1.patch_namespaced_pod = AsyncMock(side_effect=ApiException(status=403))
    with pytest.raises(SandboxError, match="network rules"):
        await driver.start_sandbox(spec.session_id)
