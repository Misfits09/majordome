"""Per-sandbox egress policy for Kubernetes.

An organization can restrict where its sandboxes may connect (``governance.egress``). Kubernetes
NetworkPolicies are *additive*, so a restricted sandbox must not also match the namespace-wide
policy that lets sandboxes reach the internet: the chart's namespace policy excludes pods labelled
``majordome.fly/egress=restricted``, and the driver gives each such pod its own policy that allows
the cluster's DNS plus the allowlisted destinations only. No entry opens a range closed to every
sandbox (``network_rules``).

Entries may be CIDR blocks, single IPs or host names. Host names are resolved once, when the
sandbox starts, and the pod is given those addresses for them (``hostAliases``), so it connects to
the very ones the policy allows. ``*.suffix`` patterns cannot be expressed: for rules that track
DNS, use a CNI with FQDN policies (e.g. Cilium) instead.
"""

from __future__ import annotations

import asyncio
import hashlib
import ipaddress
import json
import logging
import os
import re
import socket
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from kubernetes_asyncio import client

from sandbox_driver.network_rules import IPNetwork, blocked_ranges, operator_opened
from specifications.interfaces.sandbox import WorkspaceSpec

logger = logging.getLogger(__name__)
RESOLVE_TIMEOUT_SECONDS = 5.0

EGRESS_LABEL = "majordome.fly/egress"
EGRESS_RESTRICTED = "restricted"
DNS_PORT = 53


def _network_of(entry: str) -> str | None:
    try:
        return str(ipaddress.ip_network(entry, strict=False))
    except ValueError:
        return None


_HOST_ENTRY = re.compile(r"[\w*?-]+(\.[\w*?-]+)*\.?")


def entry_error(entry: str, *, host_patterns: bool) -> str | None:
    """Why an allowlist entry would allow nothing, if so. ``host_patterns``: whether the driver
    can apply ``*.suffix``."""
    if _network_of(entry) is not None:
        return None
    if not _HOST_ENTRY.fullmatch(entry):
        return (
            f"'{entry}' is not a host name, an IP address or a CIDR block (leave out the scheme, "
            "the port and the path)"
        )
    if not host_patterns and set("*?") & set(entry):
        return (
            f"'{entry}' cannot be enforced on Kubernetes, whose network policies know addresses "
            "only: list each host name, or the CIDR blocks behind them"
        )
    return None


async def resolve_hosts(entries: Iterable[str]) -> dict[str, list[str]]:
    """The addresses of every allowlist entry that is a resolvable host name."""
    names = [entry for raw in entries if (entry := raw.strip()) and _network_of(entry) is None]
    # At once: the trusted preset names dozens of hosts, and a sandbox is waiting to start.
    found = await asyncio.gather(*(_addresses_of(name) for name in names))
    return {name: addresses for name, addresses in zip(names, found, strict=True) if addresses}


async def _addresses_of(name: str) -> list[str]:
    try:
        async with asyncio.timeout(RESOLVE_TIMEOUT_SECONDS):
            infos = await asyncio.get_running_loop().getaddrinfo(
                name, None, type=socket.SOCK_STREAM
            )
    except (socket.gaierror, UnicodeError, TimeoutError):
        # Unresolvable means unreachable under this policy: the safe reading of a typo.
        logger.warning("Egress allowlist host '%s' did not resolve; it stays blocked.", name)
        return []
    return sorted({str(info[4][0]).split("%")[0] for info in infos})


def destinations(entries: Iterable[str], hosts: Mapping[str, Sequence[str]]) -> list[str]:
    """CIDR strings for the listed networks and the addresses the listed hosts resolved to."""
    cidrs = {network for raw in entries if (network := _network_of(raw.strip()))}
    for addresses in hosts.values():
        cidrs.update(str(ipaddress.ip_network(address)) for address in addresses)
    return sorted(cidrs)


async def resolve_destinations(entries: Iterable[str]) -> list[str]:
    """CIDR strings for every allowlist entry that is a network, an IP or a resolvable host."""
    listed = list(entries)
    return destinations(listed, await resolve_hosts(listed))


def blocked_for(spec: WorkspaceSpec) -> list[IPNetwork]:
    """What this sandbox may never reach: an organization that blocks internal networks also
    keeps the ranges the operator opened closed to its own."""
    return blocked_ranges([] if spec.block_internal_subnets else operator_opened())


def _within(network: IPNetwork, other: IPNetwork) -> bool:
    return network.version == other.version and network.subnet_of(other)  # type: ignore[arg-type]


def _ip_block(cidr: str, blocked: Sequence[IPNetwork]) -> client.V1IPBlock | None:
    """``cidr`` without the blocked ranges; ``None`` when nothing of it is left."""
    network = ipaddress.ip_network(cidr)
    if any(_within(network, closed) for closed in blocked):
        return None
    holes = [str(closed) for closed in blocked if _within(closed, network)]
    return client.V1IPBlock(cidr=cidr, _except=holes or None)


_DNS_LABEL = r"[a-z0-9]([-a-z0-9]{0,61}[a-z0-9])?"
_HOST_NAME = re.compile(rf"{_DNS_LABEL}(\.{_DNS_LABEL})*")


def _alias_name(entry: str) -> str | None:
    """``entry`` as ``hostAliases`` takes it (a lowercase RFC 1123 name), if it has such a
    spelling: the API server refuses the whole pod over one that does not."""
    try:
        name = entry.rstrip(".").encode("idna").decode().lower()
    except UnicodeError:
        return None
    return name if len(name) <= 253 and _HOST_NAME.fullmatch(name) else None


def host_aliases(
    hosts: Mapping[str, Sequence[str]], blocked: Sequence[IPNetwork]
) -> list[client.V1HostAlias]:
    """The pod's own entries for the listed hosts, so it asks no second answer of the DNS."""
    by_address: dict[str, set[str]] = {}
    for entry, addresses in hosts.items():
        name = _alias_name(entry)
        if name is None:
            logger.warning("'%s' cannot be pinned in the pod; the pod asks DNS for it.", entry)
            continue
        for address in addresses:
            if ":" not in address and _ip_block(f"{address}/32", blocked) is not None:
                by_address.setdefault(address, set()).add(name)
    return [
        client.V1HostAlias(ip=ip, hostnames=sorted(names))
        for ip, names in sorted(by_address.items())
    ]


# The cluster's resolver: CoreDNS pods, NodeLocal DNSCache's link-local address, and Cloud DNS
# for GKE, which answers on the metadata address (port 53 only is opened there).
DNS_PEERS_ENV = "MAJORDOME_SANDBOX_DNS_PEERS"
DEFAULT_DNS_PEERS: tuple[dict[str, Any], ...] = (
    {
        "namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "kube-system"}},
        "podSelector": {"matchLabels": {"k8s-app": "kube-dns"}},
    },
    {"ipBlock": {"cidr": "169.254.20.10/32"}},
    {"ipBlock": {"cidr": "169.254.169.254/32"}},
)


def _selector(raw: Any) -> client.V1LabelSelector | None:
    if raw is None:
        return None
    return client.V1LabelSelector(
        match_labels=raw.get("matchLabels"), match_expressions=raw.get("matchExpressions")
    )


def dns_peers() -> list[client.V1NetworkPolicyPeer]:
    """Where port 53 is allowed: ``MAJORDOME_SANDBOX_DNS_PEERS`` (JSON peers), else CoreDNS."""
    raw = os.getenv(DNS_PEERS_ENV, "").strip()
    configured = json.loads(raw) if raw else []
    return [
        client.V1NetworkPolicyPeer(
            namespace_selector=_selector(peer.get("namespaceSelector")),
            pod_selector=_selector(peer.get("podSelector")),
            ip_block=client.V1IPBlock(cidr=peer["ipBlock"]["cidr"]) if "ipBlock" in peer else None,
        )
        for peer in configured or DEFAULT_DNS_PEERS
    ]


def network_id(spec: WorkspaceSpec) -> str:
    """What a restricted pod's policy was built from; empty for an unrestricted one."""
    if not is_restricted(spec):
        return ""
    parts = [
        ",".join(sorted(e.strip().lower() for e in spec.egress_allowlist if e.strip())),
        ",".join(str(n) for n in blocked_for(spec)),
        os.getenv(DNS_PEERS_ENV, ""),
    ]
    return hashlib.sha256("#".join(parts).encode()).hexdigest()[:12]


@dataclass(frozen=True)
class PlatformPeer:
    """The platform's own pods a sandbox must reach whatever its policy (the git gateway).

    A NetworkPolicy is enforced after a Service's address is translated to a pod's, so the rule
    names the API pods (namespace and labels) and their container port, never the Service.
    """

    namespace: str
    labels: dict[str, str]
    port: int

    @classmethod
    def from_env(cls) -> PlatformPeer | None:
        namespace = os.getenv("MAJORDOME_PLATFORM_NAMESPACE", "").strip()
        raw_labels = os.getenv("MAJORDOME_PLATFORM_POD_LABELS", "")
        labels = dict(
            pair.split("=", 1) for pair in raw_labels.split(",") if "=" in pair and pair.strip()
        )
        port = os.getenv("MAJORDOME_PLATFORM_POD_PORT", "8000").strip()
        if not namespace or not labels or not port.isdigit():
            return None
        return cls(namespace, {k.strip(): v.strip() for k, v in labels.items()}, int(port))

    def rule(self) -> client.V1NetworkPolicyEgressRule:
        return client.V1NetworkPolicyEgressRule(
            to=[
                client.V1NetworkPolicyPeer(
                    namespace_selector=client.V1LabelSelector(
                        match_labels={"kubernetes.io/metadata.name": self.namespace}
                    ),
                    pod_selector=client.V1LabelSelector(match_labels=self.labels),
                )
            ],
            ports=[client.V1NetworkPolicyPort(protocol="TCP", port=self.port)],
        )


def is_restricted(spec: WorkspaceSpec) -> bool:
    """Whether the organization's governance asks for a per-sandbox policy at all."""
    return bool(spec.egress_allowlist) or spec.block_internal_subnets


def build_egress_policy(
    *,
    name: str,
    namespace: str,
    session_label: str,
    cidrs: list[str],
    labels: dict[str, str],
    blocked: Sequence[IPNetwork],
    internet_except_internal: bool = False,
    platform_peer: PlatformPeer | None = None,
) -> client.V1NetworkPolicy:
    """A NetworkPolicy allowing one pod the cluster's DNS plus connections to ``cidrs``, nothing
    else, and never to a ``blocked`` range.

    With ``internet_except_internal`` (no explicit allowlist) the pod may reach the public
    internet. ``platform_peer`` is always reachable.
    """
    rules = [
        client.V1NetworkPolicyEgressRule(
            to=dns_peers(),
            ports=[
                client.V1NetworkPolicyPort(protocol="UDP", port=DNS_PORT),
                client.V1NetworkPolicyPort(protocol="TCP", port=DNS_PORT),
            ],
        )
    ]
    if platform_peer is not None:
        rules.append(platform_peer.rule())
    allowed = ["0.0.0.0/0"] if internet_except_internal else cidrs
    peers = [
        client.V1NetworkPolicyPeer(ip_block=block)
        for cidr in allowed
        if (block := _ip_block(cidr, blocked)) is not None
    ]
    if peers:
        rules.append(client.V1NetworkPolicyEgressRule(to=peers))
    return client.V1NetworkPolicy(
        metadata=client.V1ObjectMeta(name=name, namespace=namespace, labels=labels),
        spec=client.V1NetworkPolicySpec(
            pod_selector=client.V1LabelSelector(match_labels={"agent.session.id": session_label}),
            policy_types=["Egress"],
            egress=rules,
        ),
    )
