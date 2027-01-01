"""The address a request really comes from, behind reverse proxies.

``X-Forwarded-For`` is written by whoever sends the request; only the part added by the
installation's own proxies can be believed. ``MAJORDOME_TRUSTED_PROXIES`` lists them (CIDR
ranges): the header is read only when the connection comes from one, from the right, up to the
first hop that is not one of them. Unset, the header is ignored.
"""

from __future__ import annotations

import ipaddress
import logging
import os
from collections.abc import Iterable
from functools import lru_cache

from starlette.requests import HTTPConnection

from api.auth.identity import trust_proxy_headers

logger = logging.getLogger(__name__)

TRUSTED_PROXIES_ENV = "MAJORDOME_TRUSTED_PROXIES"

Address = ipaddress.IPv4Address | ipaddress.IPv6Address
Network = ipaddress.IPv4Network | ipaddress.IPv6Network


def parse_network(value: str) -> Network:
    """A CIDR range or a single address; ``ValueError`` when it is neither."""
    return ipaddress.ip_network(value.strip(), strict=False)


def in_ranges(address: Address, ranges: Iterable[Network]) -> bool:
    return any(address.version == network.version and address in network for network in ranges)


@lru_cache(maxsize=8)
def _networks(raw: str) -> tuple[Network, ...]:
    found: list[Network] = []
    for part in raw.split(","):
        if not part.strip():
            continue
        try:
            found.append(parse_network(part))
        except ValueError:
            # Left out rather than guessed at: its proxy is then a caller like any other, and
            # a restricted trigger refuses it.
            logger.error("%s: %r is not an IP range; ignored", TRUSTED_PROXIES_ENV, part.strip())
    return tuple(found)


def _hop(raw: str) -> Address | None:
    """One hop of the header: an address, which some load balancers write with its port."""
    value = raw.strip().strip('"')
    if value.startswith("["):
        value = value[1:].partition("]")[0]
    elif value.count(":") == 1:
        value = value.partition(":")[0]
    try:
        address = ipaddress.ip_address(value)
    except ValueError:
        return None
    mapped = getattr(address, "ipv4_mapped", None)
    return mapped or address


def client_ip(conn: HTTPConnection) -> Address | None:
    """The caller's address, or ``None`` when it cannot be told (a hop that is no address)."""
    peer = _hop(conn.client.host) if conn.client else None
    trusted = _networks(os.getenv(TRUSTED_PROXIES_ENV, ""))
    if peer is None or not in_ranges(peer, trusted):
        return peer
    forwarded = ",".join(conn.headers.getlist("x-forwarded-for"))
    address: Address | None = peer
    for raw in reversed([hop for hop in forwarded.split(",") if hop.strip()]):
        address = _hop(raw)
        if address is None or not in_ranges(address, trusted):
            return address
    return address


def from_listed_proxy(conn: HTTPConnection, listed: str) -> bool:
    """Whether the connection comes from one of the ``listed`` CIDR ranges."""
    peer = _hop(conn.client.host) if conn.client else None
    return peer is not None and in_ranges(peer, _networks(listed))


def behind_unlisted_proxy(conn: HTTPConnection) -> bool:
    """Whether the request came through a private-network proxy that is not listed, so that
    everyone behind it is seen at its one address."""
    peer = _hop(conn.client.host) if conn.client else None
    return (
        peer is not None
        and peer.is_private
        and not trust_proxy_headers()
        and not in_ranges(peer, _networks(os.getenv(TRUSTED_PROXIES_ENV, "")))
        and "x-forwarded-for" in conn.headers
    )


def client_address(conn: HTTPConnection) -> str:
    """``client_ip`` as text, for throttling and the audit trail.

    An installation behind an authenticating proxy (``MAJORDOME_TRUST_PROXY_HEADERS``) has
    that proxy by definition, in the listed ranges or not: when it is not (the shipped ranges
    need not hold it), the hop it added, the last one, is the caller. The first one is whatever
    the caller wrote.
    """
    peer = _hop(conn.client.host) if conn.client else None
    listed = peer is not None and in_ranges(peer, _networks(os.getenv(TRUSTED_PROXIES_ENV, "")))
    if trust_proxy_headers() and not listed:
        last = ",".join(conn.headers.getlist("x-forwarded-for")).rpartition(",")[2]
        if (hop := _hop(last)) is not None:
            return str(hop)
    address = client_ip(conn)
    if address is not None:
        return str(address)
    return conn.client.host if conn.client else "unknown"
