"""Which addresses no sandbox may reach, on either driver.

Private, shared, link-local and metadata ranges are closed to every sandbox whatever its
organization or mission chooses. Only the operator opens one, with
``MAJORDOME_SANDBOX_ALLOWED_INTERNAL_CIDRS``. The Docker gate, the Docker egress proxy and the
Kubernetes policies all take their list from here.
"""

from __future__ import annotations

import ipaddress
import logging
import os
from collections.abc import Iterable

logger = logging.getLogger(__name__)

ALLOWED_INTERNAL_ENV = "MAJORDOME_SANDBOX_ALLOWED_INTERNAL_CIDRS"

IPNetwork = ipaddress.IPv4Network | ipaddress.IPv6Network

_BLOCKED_V4 = (
    "0.0.0.0/8",
    "10.0.0.0/8",
    "100.64.0.0/10",
    "127.0.0.0/8",
    "169.254.0.0/16",
    "172.16.0.0/12",
    "192.0.0.0/24",
    "192.0.2.0/24",
    "192.168.0.0/16",
    "198.18.0.0/15",
    "198.51.100.0/24",
    "203.0.113.0/24",
    "224.0.0.0/4",
    "240.0.0.0/4",
    # Azure's platform endpoint is a public address that only its virtual machines reach.
    "168.63.129.16/32",
)
_BLOCKED_V6 = ("::/128", "::1/128", "fc00::/7", "fe80::/10", "ff00::/8", "64:ff9b:1::/48")
_NAT64 = ipaddress.IPv6Network("64:ff9b::/96")


def parse_networks(entries: Iterable[str]) -> list[IPNetwork]:
    """The entries that are networks or addresses; anything else is reported and skipped."""
    networks: list[IPNetwork] = []
    for raw in entries:
        entry = raw.strip()
        if not entry:
            continue
        try:
            networks.append(ipaddress.ip_network(entry, strict=False))
        except ValueError:
            logger.warning("'%s' is not a network or an address; it opens nothing.", entry)
    return networks


def operator_opened() -> list[IPNetwork]:
    """The internal ranges the operator opened to sandboxes."""
    return parse_networks(os.getenv(ALLOWED_INTERNAL_ENV, "").split(","))


def subtract(network: IPNetwork, holes: Iterable[IPNetwork]) -> list[IPNetwork]:
    """``network`` without ``holes``."""
    remaining = [network]
    for hole in holes:
        kept: list[IPNetwork] = []
        for piece in remaining:
            if piece.version != hole.version or not piece.overlaps(hole):
                kept.append(piece)
            elif not piece.subnet_of(hole):  # type: ignore[arg-type]
                kept.extend(piece.address_exclude(hole))  # type: ignore[arg-type]
        remaining = kept
    return remaining


def blocked_ranges(opened: Iterable[IPNetwork] = (), extra: Iterable[str] = ()) -> list[IPNetwork]:
    """Every range a sandbox may not reach. ``extra`` adds the host's own addresses."""
    ipv4 = [ipaddress.IPv4Network(n) for n in _BLOCKED_V4]
    # An IPv4 range stays closed through NAT64's IPv6 spelling of it.
    nat64 = [
        ipaddress.IPv6Network(
            (int(_NAT64.network_address) + int(n.network_address), 96 + n.prefixlen)
        )
        for n in ipv4
    ]
    closed: list[IPNetwork] = [*ipv4, *(ipaddress.IPv6Network(n) for n in _BLOCKED_V6), *nat64]
    closed += parse_networks(extra)
    holes = list(opened)
    return [piece for network in closed for piece in subtract(network, holes)]
