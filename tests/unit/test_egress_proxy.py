"""The egress proxy applies the organization's rules after DNS resolution."""

from __future__ import annotations

import asyncio
import ipaddress
from collections.abc import AsyncIterator

import pytest
from sandbox_driver import egress_proxy
from sandbox_driver.egress_proxy import Policy


def _addr(*values: str) -> list[egress_proxy.IPAddress]:
    return [ipaddress.ip_address(v) for v in values]


LOOPBACK = "127.0.0.0/8"  # opened by the "operator" where a test's upstream is local


@pytest.mark.parametrize(
    "allow, opened, host, addresses, allowed",
    [
        ("", "", "anything.example", ["93.184.216.34"], True),
        ("", "", "internal.corp", ["10.1.2.3"], False),
        ("", "", "metadata", ["169.254.169.254"], False),
        ("", "", "loopback", ["127.0.0.1"], False),
        ("", "", "mapped", ["::ffff:10.0.0.1"], False),
        ("", "", "nat64-of-metadata", ["64:ff9b::a9fe:a9fe"], False),
        ("", "", "6to4-of-private", ["2002:a01:203::1"], False),
        ("", "", "public-v6", ["2606:4700::1111"], True),
        ("", "", "private-v6", ["fd00::1"], False),
        ("", "", "shared-range", ["100.100.100.200"], False),
        # Any internal record taints the whole name.
        ("", "", "mixed", ["93.184.216.34", "192.168.1.5"], False),
        ("", "10.1.0.0/16", "internal.corp", ["10.1.2.3"], True),
        ("", "10.1.2.3/16", "internal.corp", ["10.1.9.9"], True),  # a host's address and its mask
        ("", "10.1.0.0/16", "other.corp", ["10.2.2.3"], False),
        ("github.com", "", "github.com", ["140.82.112.3"], True),
        ("github.com", "", "GitHub.com.", ["140.82.112.3"], True),
        ("github.com", "", "evil.example", ["93.184.216.34"], False),
        ("*.pypi.org", "", "files.pypi.org", ["151.101.0.223"], True),
        ("*.pypi.org", "", "pypi.org", ["151.101.0.223"], False),
        ("*.pypi.org", "", "pypi.org.evil.example", ["93.184.216.34"], False),
        ("140.82.112.0/20", "", "any-name", ["140.82.112.3"], True),
        ("140.82.112.3/20", "", "any-name", ["140.82.113.9"], True),
        ("140.82.112.0/20", "", "any-name", ["93.184.216.34"], False),
        ("github.com", "", "github.com", ["10.0.0.9"], False),  # allow-listed name, internal IP
        ("10.0.0.0/8", "", "any-name", ["10.0.0.9"], False),  # a list never opens an internal range
        ("", "", "nxdomain.example", [], False),
    ],
)
def test_the_policy_decision_matrix(
    allow: str, opened: str, host: str, addresses: list[str], allowed: bool
) -> None:
    vetted, reason = Policy.build(allow, opened=opened).decide(host, _addr(*addresses))
    assert vetted == (_addr(*addresses) if allowed else [])
    assert allowed or reason


def test_ranges_blocked_on_top_of_the_private_ones_stay_closed() -> None:
    policy = Policy.build("", blocked="93.184.216.34/32")  # the host's own public address

    assert not policy.decide("the-host", _addr("93.184.216.34"))[0]
    assert policy.decide("elsewhere", _addr("93.184.216.35"))[0]
    # Nor through an IPv6 address that only wraps it, even where the wrapping range is opened.
    opened = Policy.build("", opened="2002::/16,64:ff9b::/96", blocked="93.184.216.34/32")
    for wrapped in ("2002:5db8:d822::1", "64:ff9b::5db8:d822", "::ffff:93.184.216.34"):
        assert not opened.decide("the-host", _addr(wrapped))[0], wrapped


class _Upstream:
    """A loopback server standing in for an external site: HTTP and a raw echo tunnel."""

    def __init__(self) -> None:
        self.requests: list[bytes] = []
        self.port = 0
        self._server: asyncio.Server | None = None

    async def start(self) -> None:
        self._server = await asyncio.start_server(self._handle, "127.0.0.1", 0)
        self.port = self._server.sockets[0].getsockname()[1]

    async def stop(self) -> None:
        assert self._server
        self._server.close()
        await self._server.wait_closed()

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        data = await reader.read(65536)
        self.requests.append(data)
        if data.startswith((b"GET ", b"POST ")):
            body = b"hello from upstream"
            writer.write(
                b"HTTP/1.1 200 OK\r\nContent-Length: %d\r\nConnection: close\r\n\r\n%s"
                % (len(body), body)
            )
        else:
            writer.write(b"echo:" + data)
        await writer.drain()
        writer.close()


@pytest.fixture
async def upstream() -> AsyncIterator[_Upstream]:
    server = _Upstream()
    await server.start()
    yield server
    await server.stop()


async def _proxy(policy: Policy) -> tuple[asyncio.Server, int]:
    server = await egress_proxy.serve(policy, "127.0.0.1", 0)
    return server, server.sockets[0].getsockname()[1]


async def _request(port: int, payload: bytes) -> bytes:
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    writer.write(payload)
    await writer.drain()
    data = await asyncio.wait_for(reader.read(65536), 5)
    writer.close()
    return data


async def test_an_allowed_http_request_is_forwarded_in_origin_form(upstream: _Upstream) -> None:
    server, port = await _proxy(Policy.build(LOOPBACK, opened=LOOPBACK))
    async with server:
        response = await _request(
            port,
            f"GET http://127.0.0.1:{upstream.port}/x?y=1 HTTP/1.1\r\nHost: 127.0.0.1\r\nProxy-Connection: keep-alive\r\n\r\n".encode(),
        )
    assert response.endswith(b"hello from upstream")
    forwarded = upstream.requests[0]
    assert forwarded.startswith(b"GET /x?y=1 HTTP/1.1\r\n")
    assert b"Proxy-Connection" not in forwarded and b"Connection: close" in forwarded


async def test_a_denied_request_gets_a_403_that_says_why_and_reaches_nothing(
    upstream: _Upstream,
) -> None:
    server, port = await _proxy(Policy.build(""))  # loopback is internal
    async with server:
        response = await _request(
            port, f"GET http://127.0.0.1:{upstream.port}/ HTTP/1.1\r\nHost: x\r\n\r\n".encode()
        )
    assert response.startswith(b"HTTP/1.1 403")
    assert b"internal address" in response
    assert upstream.requests == []


async def test_connect_tunnels_only_to_allowed_destinations(upstream: _Upstream) -> None:
    server, port = await _proxy(Policy.build(LOOPBACK, opened=LOOPBACK))
    async with server:
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        writer.write(f"CONNECT 127.0.0.1:{upstream.port} HTTP/1.1\r\nHost: x\r\n\r\n".encode())
        await writer.drain()
        assert (await reader.readuntil(b"\r\n\r\n")).startswith(b"HTTP/1.1 200")
        writer.write(b"ping")
        await writer.drain()
        assert await asyncio.wait_for(reader.read(100), 5) == b"echo:ping"
        writer.close()

    blocked, port2 = await _proxy(Policy.build("example.org", opened=LOOPBACK))
    async with blocked:
        refused = await _request(
            port2, f"CONNECT 127.0.0.1:{upstream.port} HTTP/1.1\r\n\r\n".encode()
        )
    assert refused.startswith(b"HTTP/1.1 403") and b"allowlist" in refused


async def test_the_vetted_address_is_the_one_connected_to_not_a_second_lookup(
    upstream: _Upstream, monkeypatch: pytest.MonkeyPatch
) -> None:
    lookups: list[str] = []

    async def resolve(host: str, port: int) -> list[egress_proxy.IPAddress]:
        lookups.append(host)
        return _addr("127.0.0.1")

    monkeypatch.setattr(egress_proxy, "resolve", resolve)
    server, port = await _proxy(Policy.build("app.test", opened=LOOPBACK))
    async with server:
        response = await _request(
            port,
            f"GET http://app.test:{upstream.port}/ HTTP/1.1\r\nHost: app.test\r\n\r\n".encode(),
        )
    assert response.endswith(b"hello from upstream")
    assert lookups == ["app.test"], "resolved exactly once"


async def test_only_the_listed_addresses_of_a_double_answer_are_dialled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A name answering with the attacker's address and a listed one reaches only the latter."""
    dialled: list[str] = []
    real = asyncio.open_connection

    async def resolve(host: str, port: int) -> list[egress_proxy.IPAddress]:
        return _addr("8.8.8.8", "93.184.216.34")

    async def open_connection(host: str, port: int) -> tuple[object, object]:
        if port == 9:
            dialled.append(host)
            raise OSError("unreachable")
        return await real(host, port)

    monkeypatch.setattr(egress_proxy, "resolve", resolve)
    server, port = await _proxy(Policy.build("93.184.216.0/24"))
    monkeypatch.setattr(egress_proxy.asyncio, "open_connection", open_connection)
    async with server:
        response = await _request(port, b"CONNECT attacker.example:9 HTTP/1.1\r\n\r\n")

    assert response.startswith(b"HTTP/1.1 502")
    assert dialled == ["93.184.216.34"]


async def test_a_name_that_rebinds_to_an_internal_address_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def resolve(host: str, port: int) -> list[egress_proxy.IPAddress]:
        return _addr("169.254.169.254")

    monkeypatch.setattr(egress_proxy, "resolve", resolve)
    server, port = await _proxy(Policy.build("good.example"))
    async with server:
        response = await _request(port, b"CONNECT good.example:443 HTTP/1.1\r\n\r\n")
    assert response.startswith(b"HTTP/1.1 403") and b"internal address" in response


async def test_garbage_requests_are_rejected_without_crashing_the_proxy() -> None:
    server, port = await _proxy(Policy.build(""))
    async with server:
        assert (await _request(port, b"NOT A REQUEST\r\n\r\n")).startswith(b"HTTP/1.1 400")
        assert (await _request(port, b"GET /relative HTTP/1.1\r\n\r\n")).startswith(b"HTTP/1.1 400")
        for elsewhere in (b"ftp://x.example/", b"https://x.example/", b"http:///no-host"):
            refused = await _request(port, b"GET " + elsewhere + b" HTTP/1.1\r\n\r\n")
            assert refused.startswith(b"HTTP/1.1 400"), elsewhere
        assert (await _request(port, b"GET http://x.example/ HTTP/1.1\r\n\r\n")).startswith(
            b"HTTP/1.1 403"
        ), "an unresolvable name is refused"


def test_the_platform_gateway_is_reachable_whatever_the_policy() -> None:
    policy = Policy.build("github.com", "host.docker.internal:8000")
    gateway = _addr("192.168.65.254")

    assert policy.decide("host.docker.internal", gateway, 8000) == (gateway, "")
    assert policy.decide("HOST.docker.internal.", gateway, 8000)[0]
    assert not policy.decide("host.docker.internal", gateway, 5432)[0], (
        "only the gateway's port, not the host"
    )
    assert not policy.decide("host.docker.internal", gateway)[0]


@pytest.mark.parametrize(
    "incomplete", ["gateway", "gateway:", ":8000", "gateway:http", "gateway:-1", "", " , ,"]
)
def test_an_incomplete_pinned_address_opens_nothing_and_spares_the_ones_beside_it(
    incomplete: str,
) -> None:
    policy = Policy.build("github.com", f"{incomplete}, Api:8000 ")

    assert policy.pinned == (("api", 8000),)
    assert policy.decide("api", _addr("10.0.0.5"), 8000) == (_addr("10.0.0.5"), "")
    for port in (None, 0, 80, 8000):
        assert not policy.decide("gateway", _addr("10.0.0.6"), port)[0]
        assert not policy.decide("", _addr("10.0.0.6"), port)[0]


async def test_a_sandbox_that_takes_every_connection_it_can_leaves_the_others_theirs(
    upstream: _Upstream, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(egress_proxy, "MAX_CLIENT_CONNECTIONS", 3)
    server, port = await _proxy(Policy.build("", opened="127.0.0.0/8"))
    second = await asyncio.start_server(server.proxy.handle, "::1", 0)  # type: ignore[attr-defined]
    ask = f"GET http://127.0.0.1:{upstream.port}/ HTTP/1.1\r\nHost: x\r\n\r\n".encode()

    async def request(host: str, at: int) -> bytes:
        reader, writer = await asyncio.open_connection(host, at)
        writer.write(ask)
        try:
            return await asyncio.wait_for(reader.read(), 1.5)
        finally:
            writer.close()

    # Connections that never ask for anything, more than one sandbox may hold.
    greedy = [await asyncio.open_connection("127.0.0.1", port) for _ in range(5)]
    try:
        with pytest.raises(TimeoutError):
            await request("127.0.0.1", port)
        other = second.sockets[0].getsockname()[1]
        assert b"200" in await request("::1", other)
        for _, writer in greedy:
            writer.close()
        assert b"200" in await request("127.0.0.1", port), "its own come back too"
    finally:
        for _, writer in greedy:
            writer.close()
        server.close()
        second.close()
