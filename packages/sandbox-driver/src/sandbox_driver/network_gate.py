"""The firewall of one Docker sandbox.

A small container owns the sandbox's network and runs this file: it installs the rules, then only
waits. The sandbox joins that network afterwards, without the capability to change them, so they
hold for every protocol on the address actually connected to.

Standard library only and a single file: it is shipped into the gate image as
``python3 -c <this source>`` and configured through ``GATE_CONFIG``, a JSON object with
``blocked`` (CIDRs no connection may reach), ``pinned`` (the platform's own ``host:port``) and
``proxy`` (``null``, or the ``address`` and ``port`` of the one egress proxy a restricted sandbox
reaches, and nothing else). Nothing connects *to* a sandbox. Run again in a running gate with
``replaces``, it replaces the rules and ends: ``closed`` then leaves the platform's services only.
"""

from __future__ import annotations

import ipaddress
import json
import os
import signal
import socket
import subprocess
import sys
from typing import Any

READY_LINE = "network gate ready"
RESOLV_CONF = "/etc/resolv.conf"


def resolvers(resolv_conf: str) -> list[str]:
    """The name servers the sandbox's queries go to, Docker's upstream ones included."""
    found: list[str] = []
    for line in resolv_conf.splitlines():
        words = line.split()
        if words[:1] == ["nameserver"]:
            found += words[1:2]
        elif "ExtServers:" in words:
            listed = line.split("[", 1)[-1].split("]", 1)[0].split()
            # ``host(...)`` ones are asked from the host's network, not this one.
            found += [entry for entry in listed if not entry.startswith("host(")]
    addresses = []
    for entry in found:
        try:
            addresses.append(str(ipaddress.ip_address(entry.split("%")[0])))
        except ValueError:
            continue
    return addresses


def resolve_pinned(entries: list[str]) -> list[tuple[str, int]]:
    """(address, port) of the platform's own services."""
    found: list[tuple[str, int]] = []
    for entry in entries:
        host, _, port = entry.rpartition(":")
        if not host or not port.isdigit():
            continue
        try:
            infos = socket.getaddrinfo(host.strip("[]"), int(port), type=socket.SOCK_STREAM)
        except socket.gaierror:
            print(f"cannot resolve the platform endpoint {entry}", flush=True)
            continue
        found += [(str(info[4][0]).split("%")[0], int(port)) for info in infos]
    return sorted(set(found))


def build_rules(
    config: dict[str, Any], version: int, dns: list[str], pinned: list[tuple[str, int]]
) -> str:
    """The ``iptables-restore`` input of one IP version."""

    def ours(address: str) -> bool:
        return ipaddress.ip_network(address, strict=False).version == version

    rules = [
        "-A INPUT -i lo -j ACCEPT",
        "-A INPUT -m conntrack --ctstate ESTABLISHED,RELATED -j ACCEPT",
        "-A OUTPUT -o lo -j ACCEPT",
    ]
    if not config.get("replaces"):
        # Rules put on a running sandbox hold for the connections it has open too.
        rules.append("-A OUTPUT -m conntrack --ctstate ESTABLISHED,RELATED -j ACCEPT")
    if version == 6:
        # Neighbour discovery: without it no address is reachable at all.
        rules.append("-A INPUT -p ipv6-icmp -j ACCEPT")
        rules += [
            f"-A OUTPUT -p ipv6-icmp -m icmp6 --icmpv6-type {kind} -j ACCEPT"
            for kind in (133, 135, 136)
        ]
    for server in filter(ours, dns):
        rules += [f"-A OUTPUT -d {server} -p {p} --dport 53 -j ACCEPT" for p in ("udp", "tcp")]
    rules += [
        f"-A OUTPUT -d {address} -p tcp --dport {port} -j ACCEPT"
        for address, port in pinned
        if ours(address)
    ]
    proxy = config.get("proxy")
    if config.get("closed"):
        rules.append("-A OUTPUT -j REJECT")
    elif proxy:
        # Its own proxy only: the other policies' proxies sit on the same network.
        if ours(proxy["address"]):
            rules.append(
                f"-A OUTPUT -d {proxy['address']} -p tcp --dport {proxy['port']} -j ACCEPT"
            )
        rules.append("-A OUTPUT -j REJECT")
    else:
        rules += [f"-A OUTPUT -d {cidr} -j REJECT" for cidr in filter(ours, config["blocked"])]
    header = ["*filter", ":INPUT DROP [0:0]", ":FORWARD DROP [0:0]", ":OUTPUT ACCEPT [0:0]"]
    return "\n".join([*header, *rules, "COMMIT"]) + "\n"


def _has_ipv6() -> bool:
    try:
        with open("/proc/net/if_inet6") as table:
            return any(line.split()[-1] != "lo" for line in table)
    except OSError:
        return False


def main() -> None:  # pragma: no cover - the container entrypoint
    config = json.loads(os.environ["GATE_CONFIG"])
    try:
        with open(RESOLV_CONF) as handle:
            dns = resolvers(handle.read())
    except OSError:
        dns = []
    pinned = resolve_pinned(config.get("pinned", []))
    for version, command in ((4, "iptables-restore"), (6, "ip6tables-restore")):
        rules = build_rules(config, version, dns, pinned)
        done = subprocess.run([command], input=rules.encode(), capture_output=True, check=False)
        # A sandbox whose rules could not be installed must not start.
        if done.returncode and (version == 4 or _has_ipv6()):
            print(f"{command} failed: {done.stderr.decode(errors='replace')}", flush=True)
            sys.exit(1)
    if config.get("replaces"):
        return
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    print(READY_LINE, flush=True)
    while True:
        signal.pause()


if __name__ == "__main__":  # pragma: no cover
    main()
