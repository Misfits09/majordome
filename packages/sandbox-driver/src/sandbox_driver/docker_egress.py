"""Egress enforcement for Docker sandboxes.

Every sandbox shares the network of its own gate container, whose firewall (``network_gate``)
closes private, link-local and metadata addresses, the Docker host and the other sandboxes to
every protocol. An unrestricted sandbox keeps open Internet access through it.

A restricted sandbox's gate sits on an *internal* Docker network, which has no route to anywhere,
and lets it reach only an allow-listing proxy (``egress_proxy``) that is attached to both that
network and the default one. One proxy serves every sandbox with the same policy, and a gate
opens to that proxy's address and port alone. Ordinary tools
honour the standard proxy variables set here (git, pip, npm, uv, curl); a program that opens a
raw socket finds no route, which is the point.
"""

from __future__ import annotations

import calendar
import contextlib
import hashlib
import inspect
import io
import ipaddress
import json
import logging
import os
import threading
import time
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from typing import Any

import docker
import docker.errors

from sandbox_driver import egress_proxy, network_gate
from sandbox_driver.exceptions import SandboxError
from sandbox_driver.network_rules import IPNetwork, blocked_ranges, operator_opened
from specifications.interfaces.sandbox import WorkspaceSpec

logger = logging.getLogger(__name__)

INTERNAL_NETWORK = "majordome-sandbox-egress"
# Lets sandboxes and their proxy reach services published on the Docker host (the API's git
# gateway) by the same name on Docker Desktop and on Linux engines.
HOST_GATEWAY = {"host.docker.internal": "host-gateway"}
POLICY_LABEL = "majordome.egress.policy"
PROXY_LABEL = "majordome.egress.proxy"
DEFAULT_PROXY_IMAGE = "python:3.12-slim"
PROXY_READY_TIMEOUT_SECONDS = 15.0
# Set on a gate and its sandbox: what the gate enforces, so a changed policy recreates both.
NETWORK_LABEL = "majordome.network.policy"
# Deliberately not ``majordome.session.id``: a gate is not a sandbox to adopt or count.
GATE_LABEL = "majordome.network.session"
GATE_READY_TIMEOUT_SECONDS = 30.0
# Which installation made it: several can share a Docker host. Nothing made before 0.21 has one.
INSTALLATION_LABEL = "majordome.installation"
# A gate is created just before its sandbox: the sweep leaves young ones alone.
ORPHAN_GATE_AGE_SECONDS = 600


class _SweepGate:
    """A proxy exists before the sandbox that refers to it: the sweep of unused proxies and the
    starts of sandboxes must not overlap. Starts run together; a sweep that finds one under way
    leaves it for the next time."""

    def __init__(self) -> None:
        self._condition = threading.Condition()
        self._starting = 0
        self._sweeping = False

    @contextlib.contextmanager
    def starting(self) -> Iterator[None]:
        with self._condition:
            self._condition.wait_for(lambda: not self._sweeping)
            self._starting += 1
        try:
            yield
        finally:
            with self._condition:
                self._starting -= 1

    @contextlib.contextmanager
    def sweeping(self) -> Iterator[bool]:
        """Yields False when the sweep must not run now."""
        with self._condition:
            clear = not self._starting and not self._sweeping
            self._sweeping = self._sweeping or clear
        try:
            yield clear
        finally:
            if clear:
                with self._condition:
                    self._sweeping = False
                    self._condition.notify_all()


EGRESS_STARTS = _SweepGate()


@dataclass(frozen=True)
class EgressSettings:
    """What a restricted sandbox needs to be started behind the proxy."""

    policy_id: str
    network: str
    proxy_name: str
    address: str
    port: int
    environment: dict[str, str]


def is_restricted(spec: WorkspaceSpec) -> bool:
    """Whether the sandbox reaches the outside only through the allow-listing proxy."""
    return bool(spec.egress_allowlist)


def opened_for(spec: WorkspaceSpec) -> list[IPNetwork]:
    """The internal ranges this sandbox may reach: the operator's, unless its organization
    asks to keep them closed to its own sandboxes."""
    return [] if spec.block_internal_subnets else operator_opened()


def needs_gate(spec: WorkspaceSpec) -> bool:
    """False only when the operator opened everything to an unrestricted sandbox."""
    everything = ipaddress.IPv4Network("0.0.0.0/0")
    return is_restricted(spec) or everything not in opened_for(spec)


def installation_label(installation: str) -> dict[str, str]:
    return {INSTALLATION_LABEL: installation} if installation else {}


def policy_id(spec: WorkspaceSpec, blocked: Sequence[str] = (), installation: str = "") -> str:
    canonical = "|".join(sorted(e.strip().lower() for e in spec.egress_allowlist if e.strip()))
    canonical += "#" + ",".join(str(n) for n in opened_for(spec))
    canonical += "#" + ",".join(sorted(spec.platform_endpoints))
    canonical += "#" + ",".join(blocked)
    # A release that changes the proxy must not keep serving through an older one.
    canonical += "#" + inspect.getsource(egress_proxy)
    # Another installation removes its proxies when it no longer needs them.
    canonical += f"#{installation}" if installation else ""
    return hashlib.sha256(canonical.encode()).hexdigest()[:12]


def proxy_name(policy: str) -> str:
    return f"majordome-egress-{policy}"


def proxy_port(policy: str) -> int:
    """A port of the policy's own: should Docker hand a restarted proxy's address to another
    one, a firewall opened on that address still does not open on the other proxy."""
    return 20000 + int(policy, 16) % 20000


def proxy_environment(name: str, port: int) -> dict[str, str]:
    url = f"http://{name}:{port}"
    no_proxy = "localhost,127.0.0.1,::1"
    # Java ignores the proxy variables: Maven and Gradle only take system properties.
    java = " ".join(
        f"-D{scheme}.proxyHost={name} -D{scheme}.proxyPort={port}" for scheme in ("http", "https")
    )
    return {
        "JAVA_TOOL_OPTIONS": f"{java} -Dhttp.nonProxyHosts=localhost|127.*",
        "HTTP_PROXY": url,
        "HTTPS_PROXY": url,
        "http_proxy": url,
        "https_proxy": url,
        "NO_PROXY": no_proxy,
        "no_proxy": no_proxy,
    }


def ensure_egress(
    client: docker.DockerClient,
    spec: WorkspaceSpec,
    blocked: Sequence[str],
    installation: str = "",
) -> EgressSettings:
    """Create (once) the internal network and this policy's proxy; return how to attach."""
    policy = policy_id(spec, blocked, installation)
    name = proxy_name(policy)
    port = proxy_port(policy)
    try:
        internal = client.networks.get(INTERNAL_NETWORK)
    except docker.errors.NotFound:
        try:
            internal = client.networks.create(
                INTERNAL_NETWORK,
                driver="bridge",
                internal=True,
                labels={"majordome.managed": "true"},
            )
        except docker.errors.APIError as err:
            if getattr(err.response, "status_code", None) != 409:
                raise
            internal = client.networks.get(INTERNAL_NETWORK)

    try:
        proxy = client.containers.get(name)
        if proxy.status != "running":
            proxy.start()
    except docker.errors.NotFound:
        image = proxy_image()
        try:
            client.images.get(image)
        except docker.errors.ImageNotFound:
            client.images.pull(image)
        try:
            proxy = client.containers.run(
                image=image,
                name=name,
                command=["python", "-c", inspect.getsource(egress_proxy)],
                detach=True,
                environment={
                    "EGRESS_ALLOW": ",".join(spec.egress_allowlist),
                    "EGRESS_PINNED": ",".join(spec.platform_endpoints),
                    "EGRESS_OPENED": ",".join(str(n) for n in opened_for(spec)),
                    "EGRESS_BLOCKED": ",".join(blocked),
                    "PORT": str(port),
                },
                extra_hosts=HOST_GATEWAY,
                labels={
                    "majordome.managed": "true",
                    PROXY_LABEL: policy,
                    **installation_label(installation),
                },
                cap_drop=["ALL"],
                security_opt=["no-new-privileges:true"],
                read_only=True,
                user="65534:65534",
                mem_limit="512m",
                pids_limit=256,
                restart_policy={"Name": "always"},
            )
            _attach(internal, proxy, name)
        except docker.errors.APIError as err:
            if getattr(err.response, "status_code", None) != 409:
                raise
        _wait_until_listening(client, name)
    else:
        if not any(n == INTERNAL_NETWORK for n in proxy.attrs["NetworkSettings"]["Networks"]):
            _attach(internal, proxy, name)
    return EgressSettings(
        policy,
        INTERNAL_NETWORK,
        name,
        _proxy_address(client, name),
        port,
        proxy_environment(name, port),
    )


def _attach(
    network: docker.models.networks.Network,
    proxy: docker.models.containers.Container,
    name: str,
) -> None:
    try:
        network.connect(proxy, aliases=[name])
    except docker.errors.APIError as err:
        # Another sandbox starting under the same policy attached it first.
        if getattr(err.response, "status_code", None) not in (403, 409):
            raise


def _proxy_address(client: docker.DockerClient, name: str) -> str:
    """The proxy's address on the internal network, once it has one."""
    deadline = time.monotonic() + PROXY_READY_TIMEOUT_SECONDS
    while True:
        networks = client.containers.get(name).attrs["NetworkSettings"]["Networks"]
        if address := (networks.get(INTERNAL_NETWORK) or {}).get("IPAddress"):
            return str(address)
        if time.monotonic() >= deadline:
            raise SandboxError(f"The egress proxy {name} has no address; the sandbox is not safe.")
        time.sleep(0.1)


def _wait_until_listening(client: docker.DockerClient, name: str) -> None:
    """Block until a new proxy accepts connections (its start-up line), or a short deadline.

    The proxy's Python takes a moment to start; a sandbox whose first command ran before that
    found nothing on the proxy's port and failed. Runs in the driver's worker thread, never on the loop.
    """
    deadline = time.monotonic() + PROXY_READY_TIMEOUT_SECONDS
    while time.monotonic() < deadline:
        try:
            if b"egress proxy listening" in client.containers.get(name).logs(tail=20):
                return
        except docker.errors.NotFound:
            pass
        time.sleep(0.1)
    logger.warning(
        "Egress proxy %s did not report ready within %ss", name, PROXY_READY_TIMEOUT_SECONDS
    )


def proxy_image() -> str:
    """``MAJORDOME_EGRESS_PROXY_IMAGE``; the Compose files pass it on empty when it is unset."""
    return os.getenv("MAJORDOME_EGRESS_PROXY_IMAGE", "").strip() or DEFAULT_PROXY_IMAGE


def gate_image(client: docker.DockerClient) -> str:
    """The image the gates run: ``MAJORDOME_NETWORK_GATE_IMAGE`` (with ``python3`` and
    ``iptables``), else one built once from the proxy's image (Debian or Alpine based)."""
    if configured := os.getenv("MAJORDOME_NETWORK_GATE_IMAGE", "").strip():
        try:
            client.images.get(configured)
        except docker.errors.ImageNotFound:
            client.images.pull(configured)
        return configured
    dockerfile = (
        f"FROM {proxy_image()}\n"
        "USER root\n"
        "RUN if command -v apk >/dev/null; then apk add --no-cache iptables; "
        "else apt-get update && apt-get install -y --no-install-recommends iptables "
        "&& rm -rf /var/lib/apt/lists/*; fi\n"
    )
    tag = f"majordome-network-gate:{hashlib.sha256(dockerfile.encode()).hexdigest()[:12]}"
    try:
        client.images.get(tag)
    except docker.errors.ImageNotFound:
        try:
            # ``forcerm``: a build that fails is tried at every start, and would leave a container.
            client.images.build(
                fileobj=io.BytesIO(dockerfile.encode()), tag=tag, rm=True, forcerm=True
            )
        except (docker.errors.BuildError, docker.errors.APIError) as err:
            raise SandboxError(
                "Could not build the image of the sandbox network firewall (it installs "
                "iptables). Set MAJORDOME_NETWORK_GATE_IMAGE to an image with python3 and "
                f"iptables: {err}"
            ) from err
    return tag


# A kernel booted without IPv6 has no ``if_inet6``. ``python3`` is what a gate image must have.
HOST_ADDRESS_PROBE = """
import os
for path in ("/proc/net/fib_trie", "/proc/net/if_inet6"):
    if path.endswith("fib_trie") or os.path.exists(path):
        print(open(path).read())
"""


def host_addresses(client: docker.DockerClient, image: str) -> list[str]:
    """The Docker host's own public addresses: a sandbox must not reach the host by them
    either (its private ones are closed with the private ranges)."""
    listing = client.containers.run(
        image,
        entrypoint=["python3", "-c", HOST_ADDRESS_PROBE],
        remove=True,
        network_mode="host",
        # A daemon with userns-remap refuses the host's network to a remapped container.
        userns_mode="host",
        user="65534:65534",
        cap_drop=["ALL"],
        security_opt=["no-new-privileges:true"],
        labels={"majordome.managed": "true"},
    )
    return parse_host_addresses(listing.decode(errors="replace"))


def parse_host_addresses(listing: str) -> list[str]:
    """Public addresses among ``/proc/net/fib_trie`` and ``/proc/net/if_inet6``."""
    found: set[ipaddress.IPv4Address | ipaddress.IPv6Address] = set()
    last = ""
    for line in listing.splitlines():
        words = line.split()
        if words[:1] == ["|--"]:
            last = words[1]
        elif words[:3] == ["/32", "host", "LOCAL"] and last:
            found.add(ipaddress.ip_address(last))
        elif len(words) == 6 and len(words[0]) == 32:
            found.add(ipaddress.IPv6Address(int(words[0], 16)))
    return sorted(f"{a}/{a.max_prefixlen}" for a in found if a.is_global)


@dataclass(frozen=True)
class NetworkPlan:
    """How one sandbox is attached: its gate's rules and network, and the proxy if restricted."""

    policy_id: str
    network: str
    image: str
    config: str
    proxy: EgressSettings | None


def plan_network(
    client: docker.DockerClient, spec: WorkspaceSpec, installation: str = ""
) -> NetworkPlan | None:
    """The sandbox's network, or ``None`` when the operator opened everything to it."""
    if not needs_gate(spec):
        return None
    image = gate_image(client)
    blocked = [str(n) for n in blocked_ranges(opened_for(spec), host_addresses(client, image))]
    proxy = ensure_egress(client, spec, blocked, installation) if is_restricted(spec) else None
    config: dict[str, object] = {
        "blocked": blocked,
        "pinned": sorted(spec.platform_endpoints),
        "proxy": {"address": proxy.address, "port": proxy.port} if proxy else None,
    }
    encoded = json.dumps(config, sort_keys=True)
    identity = f"{encoded}{proxy.policy_id if proxy else ''}{image}"
    identity += inspect.getsource(network_gate)
    return NetworkPlan(
        hashlib.sha256(identity.encode()).hexdigest()[:12],
        proxy.network if proxy else "bridge",
        image,
        encoded,
        proxy,
    )


def gate_is_current(
    client: docker.DockerClient, name: str, plan: NetworkPlan, sandbox_started: str = ""
) -> bool:
    """Whether the gate runs these rules and has not restarted under its sandbox (which would
    leave the sandbox on the previous, disconnected network)."""
    try:
        gate = client.containers.get(name)
    except docker.errors.NotFound:
        return False
    if gate.status != "running" or gate.labels.get(NETWORK_LABEL) != plan.policy_id:
        return False
    if _rules_were_replaced(gate):
        return False
    started = gate.attrs.get("State", {}).get("StartedAt", "")
    return not (sandbox_started and started > sandbox_started)


# Labels cannot change once a container is made, its restart policy can: this one, which does the
# same as ``always`` for a gate, tells every replica that the rules are not the labels' any more.
_REPLACED_RULES = "unless-stopped"


def _rules_were_replaced(gate: docker.models.containers.Container) -> bool:
    policy = (gate.attrs.get("HostConfig") or {}).get("RestartPolicy") or {}
    return policy.get("Name") == _REPLACED_RULES


def _environment(container: docker.models.containers.Container) -> dict[str, str]:
    listed = (container.attrs.get("Config") or {}).get("Env") or []
    return dict(entry.split("=", 1) for entry in listed if "=" in entry)


def restrict_in_place(
    client: docker.DockerClient,
    name: str,
    sandbox: docker.models.containers.Container,
    spec: WorkspaceSpec,
    plan: NetworkPlan | None,
) -> bool:
    """Bring a running sandbox no later than now under rules at least as strict as its present
    ones; True when they are exactly those. A sandbox cannot be given a proxy it was not started
    with, so where that is what it takes, its network is closed but for the platform's services."""
    try:
        gate = client.containers.get(name)
    except docker.errors.NotFound:
        if plan is not None:
            _disconnect(client, sandbox)
        return False
    if plan is None or gate.status != "running":
        return False  # Nothing is stricter; or the network went with the gate.
    before = json.loads(_environment(gate).get("GATE_CONFIG") or "{}")
    if plan.proxy is None and before.get("proxy"):
        return False
    if plan.proxy is not None and _allows_as_much(client, sandbox, before, spec, plan):
        return False
    rules = {**json.loads(plan.config), "replaces": True, "closed": plan.proxy is not None}
    _replace_rules(gate, rules)
    return plan.proxy is None


def _allows_as_much(
    client: docker.DockerClient,
    sandbox: docker.models.containers.Container,
    before: dict[str, Any],
    spec: WorkspaceSpec,
    plan: NetworkPlan,
) -> bool:
    """Whether everything the sandbox reaches now is still allowed: its rules may then stay."""
    if not before.get("proxy") or not set(json.loads(plan.config)["blocked"]) <= set(
        before.get("blocked", [])
    ):
        return False
    try:
        proxy = client.containers.get(proxy_name(sandbox.labels.get(POLICY_LABEL, "")))
    except docker.errors.NotFound:
        return True  # Nothing is reachable without it.
    listed = {entry.lower() for entry in _environment(proxy).get("EGRESS_ALLOW", "").split(",")}
    return listed <= {entry.strip().lower() for entry in spec.egress_allowlist}


def _replace_rules(gate: docker.models.containers.Container, rules: dict[str, Any]) -> None:
    # First: a gate whose rules are half replaced must not pass for one that has its labels'.
    # (The library's types leave this policy out.)
    gate.update(restart_policy={"Name": _REPLACED_RULES})  # type: ignore[arg-type]
    done = gate.exec_run(
        ["python3", "-c", inspect.getsource(network_gate)],
        environment={"GATE_CONFIG": json.dumps(rules)},
        user="0:0",
    )
    if done.exit_code:
        said = done.output if isinstance(done.output, bytes) else b""
        raise SandboxError(
            "The sandbox's new network rules could not be applied: "
            f"{said.decode(errors='replace')[-500:]}"
        )


def _disconnect(client: docker.DockerClient, sandbox: docker.models.containers.Container) -> None:
    """Close the network of a sandbox made without a firewall, while the operator had opened
    everything."""
    for network in sandbox.attrs.get("NetworkSettings", {}).get("Networks") or {}:
        client.networks.get(network).disconnect(sandbox, force=True)


def ensure_gate(
    client: docker.DockerClient,
    name: str,
    session_id: str,
    plan: NetworkPlan,
    installation: str = "",
) -> None:
    """Start the sandbox's gate and wait until its rules are installed."""
    if gate_is_current(client, name, plan):
        return
    remove_container(client, name)
    try:
        client.containers.run(
            image=plan.image,
            name=name,
            entrypoint=["python3", "-c", inspect.getsource(network_gate)],
            detach=True,
            init=True,
            network=plan.network,
            extra_hosts=HOST_GATEWAY,
            environment={"GATE_CONFIG": plan.config},
            labels={
                "majordome.managed": "true",
                GATE_LABEL: session_id,
                NETWORK_LABEL: plan.policy_id,
                **installation_label(installation),
            },
            cap_drop=["ALL"],
            cap_add=["NET_ADMIN", "NET_RAW"],
            security_opt=["no-new-privileges:true"],
            user="0:0",
            mem_limit="64m",
            pids_limit=32,
            # A restarted daemon gets the rules back before anything can join the network.
            restart_policy={"Name": "always"},
        )
    except docker.errors.APIError as err:
        if getattr(err.response, "status_code", None) != 409:
            raise
    _wait_until_guarded(client, name)


def _wait_until_guarded(client: docker.DockerClient, name: str) -> None:
    deadline = time.monotonic() + GATE_READY_TIMEOUT_SECONDS
    logs = b""
    while time.monotonic() < deadline:
        gate = client.containers.get(name)
        logs = gate.logs(tail=20)
        if gate.status == "running" and network_gate.READY_LINE.encode() in logs:
            return
        if gate.status in ("exited", "dead", "restarting"):
            break
        time.sleep(0.1)
    remove_container(client, name)
    raise SandboxError(
        "The sandbox's network firewall could not be installed, so it was not started: "
        f"{logs.decode(errors='replace')[-800:]}"
    )


def remove_container(client: docker.DockerClient, name: str) -> None:
    try:
        client.containers.get(name).remove(force=True)
    except docker.errors.NotFound:
        pass


def remove_unused_proxies(client: docker.DockerClient, installation: str = "") -> list[str]:
    """Remove gates whose sandbox is gone, then proxies no sandbox refers to any more: this
    installation's, and those of a release that did not say whose they are."""
    with EGRESS_STARTS.sweeping() as clear:
        return _remove_unused(client, installation) if clear else []


def _is_ours(container: docker.models.containers.Container, installation: str) -> bool:
    made_by = container.labels.get(INSTALLATION_LABEL, "")
    if made_by == installation:
        return True
    # Unnamed: perhaps another installation's, about to start the sandbox that needs it.
    return not made_by and container_age(container) > ORPHAN_GATE_AGE_SECONDS


def _remove_unused(client: docker.DockerClient, installation: str) -> list[str]:
    sandboxes = client.containers.list(all=True, filters={"label": "majordome.session.id"})
    running = {c.labels.get("majordome.session.id") for c in sandboxes}
    _remove_orphan_gates(client, running, installation)
    in_use = {
        c.labels.get(POLICY_LABEL)
        for c in client.containers.list(all=True, filters={"label": POLICY_LABEL})
    }
    removed: list[str] = []
    for proxy in client.containers.list(all=True, filters={"label": PROXY_LABEL}):
        if proxy.labels.get(PROXY_LABEL) not in in_use and _is_ours(proxy, installation):
            proxy.remove(force=True)
            removed.append(proxy.name or proxy.short_id)
    return removed


def container_age(container: docker.models.containers.Container) -> float:
    """Seconds since it was created; 0 when that cannot be told."""
    created = str(container.attrs.get("Created", ""))[:19]
    try:
        return time.time() - calendar.timegm(time.strptime(created, "%Y-%m-%dT%H:%M:%S"))
    except ValueError:
        return 0.0


def _remove_orphan_gates(
    client: docker.DockerClient, sessions: set[str | None], installation: str
) -> None:
    for gate in client.containers.list(all=True, filters={"label": GATE_LABEL}):
        if gate.labels.get(GATE_LABEL) in sessions:
            continue
        if container_age(gate) > ORPHAN_GATE_AGE_SECONDS and _is_ours(gate, installation):
            try:
                gate.remove(force=True)
            except docker.errors.NotFound:
                pass
