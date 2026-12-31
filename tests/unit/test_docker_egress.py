"""Every Docker sandbox sits behind its gate's firewall; a restricted one behind a proxy too."""

from __future__ import annotations

import ipaddress
import json
import subprocess
import sys
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import docker
import docker.errors
import pytest
import yaml
from sandbox_driver import docker_egress
from sandbox_driver.docker_driver import DockerSandboxDriver
from sandbox_driver.docker_egress import (
    GATE_LABEL,
    INTERNAL_NETWORK,
    NETWORK_LABEL,
    POLICY_LABEL,
    PROXY_LABEL,
    ensure_egress,
    is_restricted,
    parse_host_addresses,
    policy_id,
    proxy_environment,
    proxy_port,
    remove_unused_proxies,
)
from sandbox_driver.exceptions import SandboxError
from sandbox_driver.network_gate import READY_LINE, build_rules, resolvers
from sandbox_driver.network_rules import ALLOWED_INTERNAL_ENV
from sandbox_driver.sandbox_use import SandboxUse

from specifications.interfaces.sandbox import WorkspaceSpec

REPO_ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def nothing_runs(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every sandbox answers that nothing runs in it."""
    monkeypatch.setattr(
        "sandbox_driver.replacement.sandbox_use", AsyncMock(return_value=SandboxUse())
    )


def _spec(
    allow: list[str] | None = None, block: bool = False, session: str = "s1"
) -> WorkspaceSpec:
    return WorkspaceSpec(
        session_id=session,
        tenant_org_id="o",
        tenant_user_id="u",
        container_image="img:1",
        egress_allowlist=allow or [],
        block_internal_subnets=block,
    )


class _Daemon:
    """Just enough of Docker: containers that exist once run, and keep their labels."""

    def __init__(self, gate_logs: str = READY_LINE, gate_status: str = "running") -> None:
        self.gate_logs, self.gate_status = gate_logs, gate_status
        self.userns_remap = False
        self.containers_by_name: dict[str, MagicMock] = {}
        self.runs: list[dict[str, Any]] = []
        self.client = MagicMock()
        self.client.containers.get.side_effect = self._get
        self.client.containers.run.side_effect = self._run
        network = MagicMock()
        network.attrs = {"IPAM": {"Config": [{"Subnet": "172.30.0.0/16", "Gateway": "172.30.0.1"}]}}
        self.client.networks.get.return_value = network

    def _get(self, name: str) -> MagicMock:
        if name not in self.containers_by_name:
            raise docker.errors.NotFound(name)
        return self.containers_by_name[name]

    def _run(self, image: str = "", **kwargs: Any) -> Any:
        if kwargs.get("network_mode") == "host":
            # A daemon with userns-remap refuses the host's network to a remapped container.
            if self.userns_remap and kwargs.get("userns_mode") != "host":
                raise docker.errors.APIError("cannot share the host's network namespace")
            return b""
        self.runs.append(kwargs)
        name = kwargs["name"]
        is_gate = GATE_LABEL in kwargs.get("labels", {})
        container = MagicMock(
            status=self.gate_status if is_gate else "running", labels=kwargs.get("labels", {})
        )
        container.logs.return_value = (self.gate_logs if is_gate else "listening").encode()
        if name.startswith("majordome-egress-"):
            container.logs.return_value = b"egress proxy listening"
        attached = {INTERNAL_NETWORK: {"IPAddress": f"172.30.0.{len(self.runs) + 1}"}}
        container.attrs = {"NetworkSettings": {"Networks": attached}, "State": {}}
        container.remove.side_effect = lambda **kw: self.containers_by_name.pop(name, None)
        self.containers_by_name[name] = container
        return container

    def run_of(self, name: str) -> dict[str, Any]:
        return next(run for run in reversed(self.runs) if run["name"] == name)


async def _start(daemon: _Daemon, spec: WorkspaceSpec) -> DockerSandboxDriver:
    driver = DockerSandboxDriver(client=daemon.client, default_image="img:1")
    await driver.ensure_workspace(spec)
    await driver.start_sandbox(spec.session_id)
    return driver


def _blocks(daemon: _Daemon, address: str) -> bool:
    config = json.loads(daemon.run_of("sandbox_net_s1")["environment"]["GATE_CONFIG"])
    return any(ipaddress.ip_address(address) in ipaddress.ip_network(c) for c in config["blocked"])


INTERNAL = ["10.1.2.3", "172.17.0.1", "192.168.65.254", "169.254.169.254", "100.100.100.200"]


async def test_an_ungoverned_sandbox_shares_a_firewall_that_closes_internal_addresses() -> None:
    daemon = _Daemon()
    await _start(daemon, _spec())

    gate = daemon.run_of("sandbox_net_s1")
    assert gate["network"] == "bridge" and gate["cap_add"] == ["NET_ADMIN", "NET_RAW"]
    assert all(_blocks(daemon, address) for address in INTERNAL)
    assert not _blocks(daemon, "93.184.216.34")

    sandbox = daemon.run_of("sandbox_ctr_s1")
    assert sandbox["network_mode"] == "container:sandbox_net_s1"
    assert "network" not in sandbox and "extra_hosts" not in sandbox
    assert "NET_RAW" in sandbox["cap_drop"] or sandbox["cap_drop"] == ["ALL"]
    assert "HTTPS_PROXY" not in sandbox["environment"] and POLICY_LABEL not in sandbox["labels"]


async def test_only_the_operator_opens_a_range_and_an_organization_may_keep_it_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(ALLOWED_INTERNAL_ENV, "10.1.0.0/16")
    opened, closed = _Daemon(), _Daemon()
    await _start(opened, _spec())
    await _start(closed, _spec(block=True))

    assert not _blocks(opened, "10.1.2.3") and _blocks(opened, "10.2.0.1")
    assert _blocks(closed, "10.1.2.3")


async def test_opening_everything_restores_the_plain_default_network(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(ALLOWED_INTERNAL_ENV, "0.0.0.0/0,::/0")
    daemon = _Daemon()
    await _start(daemon, _spec())

    assert [run["name"] for run in daemon.runs] == ["sandbox_ctr_s1"]
    assert daemon.runs[0]["extra_hosts"] and "network_mode" not in daemon.runs[0]


async def test_a_restricted_sandbox_can_only_reach_its_proxy() -> None:
    daemon = _Daemon()
    await _start(daemon, _spec(["github.com"]))

    gate = daemon.run_of("sandbox_net_s1")
    assert gate["network"] == INTERNAL_NETWORK
    route = json.loads(gate["environment"]["GATE_CONFIG"])["proxy"]
    sandbox = daemon.run_of("sandbox_ctr_s1")
    name = f"majordome-egress-{sandbox['labels'][POLICY_LABEL]}"
    proxy = daemon.containers_by_name[name]
    address = proxy.attrs["NetworkSettings"]["Networks"][INTERNAL_NETWORK]["IPAddress"]
    port = int(daemon.run_of(name)["environment"]["PORT"])
    assert route == {"address": address, "port": port}
    assert sandbox["environment"]["HTTPS_PROXY"] == f"http://{name}:{port}"


async def test_a_daemon_with_userns_remap_still_starts_sandboxes() -> None:
    daemon = _Daemon()
    daemon.userns_remap = True
    await _start(daemon, _spec())
    assert daemon.run_of("sandbox_ctr_s1")


def test_the_host_probe_works_on_a_kernel_without_ipv6(tmp_path: Path) -> None:
    (tmp_path / "fib_trie").write_text("  |-- 93.184.216.34\n     /32 host LOCAL\n")
    script = docker_egress.HOST_ADDRESS_PROBE.replace("/proc/net", str(tmp_path))
    listing = subprocess.run(
        [sys.executable, "-c", script], capture_output=True, text=True, check=True
    )
    assert parse_host_addresses(listing.stdout) == ["93.184.216.34/32"]


@pytest.mark.usefixtures("nothing_runs")
async def test_a_running_sandbox_is_kept_only_while_its_firewall_matches() -> None:
    daemon = _Daemon()
    driver = await _start(daemon, _spec())
    await driver.start_sandbox("s1")
    assert len(daemon.runs) == 2, "the same policy reuses both containers"

    # One from before the firewall existed has no label: it is replaced, not reused.
    del daemon.containers_by_name["sandbox_ctr_s1"].labels[NETWORK_LABEL]
    await driver.start_sandbox("s1")
    assert [run["name"] for run in daemon.runs[2:]] == ["sandbox_ctr_s1"]

    # A policy that changed replaces the gate and the sandbox.
    await driver.ensure_workspace(_spec(["github.com"]))
    await driver.start_sandbox("s1")
    assert [run["name"] for run in daemon.runs[3:]][-2:] == ["sandbox_net_s1", "sandbox_ctr_s1"]

    await driver.hibernate_sandbox("s1")
    assert "sandbox_net_s1" not in daemon.containers_by_name


async def test_a_sandbox_whose_firewall_cannot_be_installed_does_not_start() -> None:
    daemon = _Daemon(gate_logs="iptables-restore failed", gate_status="exited")
    with pytest.raises(SandboxError, match="iptables-restore failed"):
        await _start(daemon, _spec())

    assert "sandbox_ctr_s1" not in daemon.containers_by_name
    assert "sandbox_net_s1" not in daemon.containers_by_name


def _rules(proxy: dict[str, Any] | None) -> list[str]:
    config = {"blocked": ["10.0.0.0/8", "172.16.0.0/12", "fc00::/7"], "proxy": proxy}
    return build_rules(config, 4, ["192.168.1.1"], [("172.17.0.1", 8000)]).splitlines()


def test_the_platform_and_the_resolver_are_allowed_before_internal_ranges_are_refused() -> None:
    rules = _rules(None)
    refused = rules.index("-A OUTPUT -d 172.16.0.0/12 -j REJECT")
    assert rules.index("-A OUTPUT -d 172.17.0.1 -p tcp --dport 8000 -j ACCEPT") < refused
    assert "-A OUTPUT -d 192.168.1.1 -p udp --dport 53 -j ACCEPT" in rules
    assert ":INPUT DROP [0:0]" in rules, "no other sandbox connects in"
    assert not any("fc00" in rule for rule in rules)


def test_a_restricted_sandbox_has_no_route_but_its_own_proxy() -> None:
    rules = _rules({"address": "172.30.0.5", "port": 23456})
    accepted = [rule for rule in rules if "172.30." in rule]
    # Not the network's host address, and not another policy's proxy next to its own.
    assert accepted == ["-A OUTPUT -d 172.30.0.5 -p tcp --dport 23456 -j ACCEPT"]
    assert rules.index(accepted[0]) < rules.index("-A OUTPUT -j REJECT") == len(rules) - 2


def test_the_resolvers_docker_forwards_to_from_the_sandbox_are_found() -> None:
    conf = "nameserver 127.0.0.11\n# ExtServers: [192.168.5.2 host(127.0.0.53)]\n"
    assert resolvers(conf) == ["127.0.0.11", "192.168.5.2"]


def test_only_the_hosts_public_addresses_need_listing() -> None:
    listing = (
        "  |-- 203.0.113.9\n     /32 host LOCAL\n  |-- 93.184.216.34\n     /32 host LOCAL\n"
        "  |-- 93.184.216.0\n     /24 link UNICAST\n"
        "2a00145040070810000000000000200e 02 40 00 00 eth0\n"
    )
    assert parse_host_addresses(listing) == [
        "2a00:1450:4007:810::200e/128",
        "93.184.216.34/32",
    ]


def test_only_an_allowlist_needs_the_proxy() -> None:
    assert not is_restricted(_spec())
    assert not is_restricted(_spec(block=True))
    assert is_restricted(_spec(["github.com"]))


def test_the_same_policy_shares_one_proxy_whatever_the_order_or_case() -> None:
    a = policy_id(_spec(["GitHub.com", "pypi.org"]))
    b = policy_id(_spec(["pypi.org", "github.com "]))
    assert a == b
    assert a != policy_id(_spec(["pypi.org"]))
    assert a != policy_id(_spec(["github.com", "pypi.org"]), ["93.184.216.34/32"])


def test_the_sandbox_is_told_to_use_the_proxy_for_everything_but_itself() -> None:
    port = proxy_port(policy_id(_spec(["github.com"])))
    assert port != proxy_port(policy_id(_spec(["pypi.org"])))
    env = proxy_environment("majordome-egress-abc", port)
    assert env["HTTPS_PROXY"] == env["https_proxy"] == f"http://majordome-egress-abc:{port}"
    assert "-Dhttps.proxyHost=majordome-egress-abc" in env["JAVA_TOOL_OPTIONS"]
    assert "127.0.0.1" in env["NO_PROXY"]


def test_first_use_creates_an_internal_network_and_a_locked_down_proxy() -> None:
    daemon = _Daemon()
    daemon.client.networks.get.side_effect = docker.errors.NotFound("x")
    spec = _spec(["github.com", "10.0.0.0/8"])
    settings = ensure_egress(daemon.client, spec, ["10.0.0.0/8"])

    created = daemon.client.networks.create.call_args
    assert created.args[0] == INTERNAL_NETWORK and created.kwargs["internal"] is True

    run = daemon.run_of(settings.proxy_name)
    assert run["environment"]["EGRESS_ALLOW"] == "github.com,10.0.0.0/8"
    assert run["environment"]["EGRESS_BLOCKED"] == "10.0.0.0/8"
    assert run["environment"]["EGRESS_OPENED"] == ""
    assert run["cap_drop"] == ["ALL"] and run["read_only"] is True
    assert run["user"] == "65534:65534" and "no-new-privileges:true" in run["security_opt"]
    assert run["labels"][PROXY_LABEL] == settings.policy_id
    assert run["command"][:2] == ["python", "-c"] and "class EgressProxy" in run["command"][2]
    assert settings.network == INTERNAL_NETWORK


def test_an_existing_proxy_and_network_are_reused() -> None:
    daemon = _Daemon()
    ensure_egress(daemon.client, _spec(["github.com"]), [])
    ensure_egress(daemon.client, _spec(["github.com"]), [])
    daemon.client.networks.create.assert_not_called()
    assert len(daemon.runs) == 1


def test_proxies_and_gates_nobody_uses_are_removed_and_used_ones_kept() -> None:
    used = MagicMock(labels={PROXY_LABEL: "aaa"})
    unused = MagicMock(labels={PROXY_LABEL: "bbb"})
    unused.name = "majordome-egress-bbb"
    sandbox = MagicMock(labels={POLICY_LABEL: "aaa", "majordome.session.id": "live"})
    old = {"Created": "2020-01-01T00:00:00.000Z"}
    kept_gate = MagicMock(labels={GATE_LABEL: "live"}, attrs=old)
    orphan_gate = MagicMock(labels={GATE_LABEL: "gone"}, attrs=old)
    client = MagicMock()
    listed = {
        "majordome.session.id": [sandbox],
        GATE_LABEL: [kept_gate, orphan_gate],
        POLICY_LABEL: [sandbox],
        PROXY_LABEL: [used, unused],
    }
    client.containers.list.side_effect = lambda **kw: listed[kw["filters"]["label"]]

    assert remove_unused_proxies(client) == ["majordome-egress-bbb"]
    unused.remove.assert_called_once_with(force=True)
    orphan_gate.remove.assert_called_once_with(force=True)
    used.remove.assert_not_called()
    kept_gate.remove.assert_not_called()


def test_the_gate_image_is_built_once_unless_one_is_configured(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = MagicMock()
    client.images.get.side_effect = [docker.errors.ImageNotFound("x"), MagicMock()]
    first = docker_egress.gate_image(client)
    assert docker_egress.gate_image(client) == first
    client.images.build.assert_called_once()

    # The Compose files pass an unset variable on as an empty one, and a mirror's image as named.
    for value, base in (("", "python:3.12-slim"), ("mirror/python:3", "mirror/python:3")):
        monkeypatch.setenv("MAJORDOME_EGRESS_PROXY_IMAGE", value)
        client.images.get.side_effect = docker.errors.ImageNotFound("x")
        docker_egress.gate_image(client)
        dockerfile = client.images.build.call_args.kwargs["fileobj"].getvalue().decode()
        assert dockerfile.startswith(f"FROM {base}\n")

    monkeypatch.setenv("MAJORDOME_NETWORK_GATE_IMAGE", "mirror/gate:1")
    client.images.get.side_effect = None
    assert docker_egress.gate_image(client) == "mirror/gate:1"


@pytest.mark.parametrize("name", ["docker-compose.yml", "docker-compose.prod.yml"])
def test_the_compose_files_pass_on_the_sandbox_network_settings(name: str) -> None:
    compose = yaml.safe_load((REPO_ROOT / "deploy" / name).read_text())
    environment = compose["services"]["backend"]["environment"]
    for setting in (
        ALLOWED_INTERNAL_ENV,
        "MAJORDOME_EGRESS_PROXY_IMAGE",
        "MAJORDOME_NETWORK_GATE_IMAGE",
    ):
        assert environment.get(setting) == f"${{{setting}:-}}"
