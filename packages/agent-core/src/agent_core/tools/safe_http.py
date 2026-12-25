"""SSRF-safe HTTP fetching for agent tools.

An agent fetches URLs chosen by a model that may be steered by untrusted page or chat content,
so a fetch must never reach the platform's own network (cloud metadata, the database, the
control plane). Every hop is resolved and checked, the connection is pinned to the address that
was checked (defeating DNS rebinding), and body size is capped.

The same holds for every endpoint a member can register: ``pin_public`` for a client of ours,
``public_endpoint`` around a call made by a library that owns its client.
"""

from __future__ import annotations

import asyncio
import importlib
import ipaddress
import os
import socket
import urllib.request
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable, Iterator
from contextlib import AbstractContextManager, asynccontextmanager, contextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import dataclass
from functools import partial
from types import SimpleNamespace
from typing import Any
from urllib.parse import urljoin, urlparse

import httpx

MAX_REDIRECTS = 5
MAX_RESPONSE_BYTES = 5_000_000
MAX_ERROR_BYTES = 16 * 1024
ALLOW_PRIVATE_ENV = "MAJORDOME_WEB_FETCH_ALLOW_PRIVATE"
PROXY_ENV = "MAJORDOME_WEB_FETCH_PROXY"

IPAddress = ipaddress.IPv4Address | ipaddress.IPv6Address
_NAT64 = ipaddress.IPv6Network("64:ff9b::/96")


class UnsafeURLError(ValueError):
    """The URL is malformed or points somewhere agents may not fetch from."""


class DownloadTooLargeError(ValueError):
    """A download went past the bytes its caller accepts."""


@dataclass(frozen=True)
class ResolvedTarget:
    host: str
    address: str


def is_public_address(address: IPAddress) -> bool:
    """True only for globally routable addresses (not private, loopback, link-local, CGNAT...)."""
    if isinstance(address, ipaddress.IPv6Address):
        if address.ipv4_mapped is not None:
            address = address.ipv4_mapped
        elif address in _NAT64:
            # A NAT64 gateway connects to the IPv4 address in the last four bytes.
            address = ipaddress.IPv4Address(int(address) & 0xFFFFFFFF)
        elif address.sixtofour is not None:
            address = address.sixtofour
    return address.is_global and not address.is_multicast


def private_fetch_allowed() -> bool:
    """Self-hosters may opt in to fetching internal URLs (docs sites, internal wikis)."""
    return os.getenv(ALLOW_PRIVATE_ENV, "").lower() in {"1", "true", "yes"}


async def resolve_public_target(url: str) -> ResolvedTarget:
    """Validate ``url`` and return the single address the request must connect to."""
    parsed = urlparse(url)
    if parsed.scheme not in {"http", "https"}:
        raise UnsafeURLError(f"Only http and https URLs are supported, got '{parsed.scheme}'.")
    host = parsed.hostname
    if not host:
        raise UnsafeURLError("The URL has no host.")

    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    addresses = await _vetted_addresses(host, port)
    return ResolvedTarget(host=host, address=addresses[0])


async def _vetted_addresses(host: str, port: int) -> list[str]:
    """The addresses ``host`` resolves to now, refused unless every one may be connected to."""
    try:
        infos = await asyncio.get_running_loop().getaddrinfo(
            host, port, type=socket.SOCK_STREAM, proto=socket.IPPROTO_TCP
        )
    except socket.gaierror as err:
        raise UnsafeURLError(f"Could not resolve '{host}'.") from err
    return _vetted(host, infos)


def _vetted(host: str, infos: Iterable[Any]) -> list[str]:
    """The addresses of a ``getaddrinfo`` answer, refused unless every one may be connected to."""
    addresses = [ipaddress.ip_address(str(info[4][0]).split("%")[0]) for info in infos]
    if not addresses:
        raise UnsafeURLError(f"'{host}' has no address.")
    if not private_fetch_allowed():
        _refuse_private(host, addresses)
    return [str(address) for address in addresses]


def _refuse_private(host: str, addresses: Iterable[IPAddress]) -> None:
    # Every record must be public: a host that also resolves privately is a rebinding vector.
    for address in addresses:
        if not is_public_address(address):
            raise UnsafeURLError(
                f"'{host}' resolves to a non-public address ({address}); fetching it is blocked."
            )


class _PublicBackend:
    """An httpcore network backend that resolves, checks and connects to the checked address,
    so no second DNS answer is ever used. TLS still verifies the URL's host name."""

    def __init__(self, inner: Any, refused: type[Exception]) -> None:
        self._inner = inner
        self._refused = refused

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,  # noqa: ASYNC109 - httpcore's backend interface
        local_address: str | None = None,
        socket_options: Any = None,
    ) -> Any:
        try:
            async with asyncio.timeout(timeout):
                addresses = await _vetted_addresses(host, port)
        except (UnsafeURLError, TimeoutError) as err:
            raise self._refused(str(err)) from err
        for index, address in enumerate(addresses):
            try:
                return await self._inner.connect_tcp(
                    address, port, timeout, local_address, socket_options
                )
            except Exception:
                if index == len(addresses) - 1:
                    raise

    async def connect_unix_socket(self, *args: Any, **kwargs: Any) -> Any:
        raise self._refused("Unix sockets are not a public destination.")

    async def sleep(self, seconds: float) -> None:
        await asyncio.sleep(seconds)


def pin_public[ClientT](client: ClientT) -> ClientT:
    """Make an ``httpx`` (or ``httpx2``) client connect only to public addresses, checked as it
    connects. A configured proxy keeps its own connection; the proxy then enforces its rules."""
    # A transport of the caller's own (a test's) has no connection pool to guard.
    pool = getattr(client._transport, "_pool", None)  # type: ignore[attr-defined]
    if pool is not None and not private_fetch_allowed():
        core = importlib.import_module(type(pool).__module__.partition(".")[0])
        pool._network_backend = _PublicBackend(pool._network_backend, core.ConnectError)
    return client


# Set around a call whose client a library owns (LiteLLM's), and read where that library resolves.
_PUBLIC_ONLY: ContextVar[bool] = ContextVar("majordome_public_only", default=False)
_guarded = False


def _is_proxy(host: str, port: int) -> bool:
    """Whether this connection goes to a proxy the environment names: that proxy then enforces
    its own rules. A library that uses none for the URL (``NO_PROXY``, a proxy for the other
    scheme only) connects to the endpoint itself, and is checked like any other."""
    default_ports = {"http": 80, "https": 443}
    for scheme, url in urllib.request.getproxies().items():
        if scheme not in {"http", "https", "all"}:
            continue
        proxy = urlparse(url if "://" in url else f"http://{url}")
        try:
            proxy_port = proxy.port or default_ports.get(proxy.scheme, 1080)
        except ValueError:
            continue
        if proxy.hostname == host.lower() and proxy_port == port:
            return True
    return False


def _guard_library_clients() -> None:
    """Check the addresses a library connects to while ``_PUBLIC_ONLY`` is set: aiohttp,
    httpcore, and every blocking client (LiteLLM runs some providers with one, in a thread that
    inherits the context), which dials through one of two functions."""
    global _guarded
    if _guarded:
        return
    import aiohttp
    import httpcore
    import urllib3.util.connection
    from httpcore._backends.auto import AutoBackend

    resolve_host = aiohttp.TCPConnector._resolve_host
    connect_tcp = AutoBackend.connect_tcp

    async def guarded_resolve(self: Any, host: str, port: int, *args: Any, **kwargs: Any) -> Any:
        results = await resolve_host(self, host, port, *args, **kwargs)
        if _PUBLIC_ONLY.get() and not _is_proxy(host, port):
            try:
                _refuse_private(host, [ipaddress.ip_address(r["host"]) for r in results])
            except UnsafeURLError as err:
                raise OSError(str(err)) from err
        return results

    async def guarded_connect(self: Any, host: str, port: int, *args: Any, **kwargs: Any) -> Any:
        dial: Callable[..., Awaitable[Any]] = partial(connect_tcp, self)
        if _PUBLIC_ONLY.get() and not _is_proxy(host, port):
            dial = _PublicBackend(
                SimpleNamespace(connect_tcp=dial), httpcore.ConnectError
            ).connect_tcp
        return await dial(host, port, *args, **kwargs)

    aiohttp.TCPConnector._resolve_host = guarded_resolve  # type: ignore[method-assign]
    AutoBackend.connect_tcp = guarded_connect  # type: ignore[method-assign]
    # httpcore's blocking backend and ``http.client`` use the first, requests and botocore the other.
    socket.create_connection = _guarded_dial(socket.create_connection)
    urllib3.util.connection.create_connection = _guarded_dial(
        urllib3.util.connection.create_connection
    )
    _refuse_redirects()
    _guarded = True


def _refuse_redirects() -> None:
    """Follow no redirect while ``_PUBLIC_ONLY`` is set. Checking the addresses connected to is
    not enough: LiteLLM's clients share their connections, so a redirect to an internal service
    another call just used would travel on a connection that is already open."""
    import aiohttp
    import requests

    send, send_blocking = httpx.AsyncClient._send_single_request, httpx.Client._send_single_request
    request_aiohttp, send_requests = aiohttp.ClientSession._request, requests.Session.send

    async def guarded_send(self: httpx.AsyncClient, request: httpx.Request) -> httpx.Response:
        if not _PUBLIC_ONLY.get():
            return await send(self, request)
        request.headers["accept-encoding"] = "identity"
        response = await send(self, request)
        if response.status_code < 300:
            return response
        try:
            body = await anext(response.aiter_raw(MAX_ERROR_BYTES), b"")
        finally:
            await response.aclose()
        return _bounded_refusal(response, body)

    def guarded_send_blocking(self: httpx.Client, request: httpx.Request) -> httpx.Response:
        if not _PUBLIC_ONLY.get():
            return send_blocking(self, request)
        request.headers["accept-encoding"] = "identity"
        response = send_blocking(self, request)
        if response.status_code < 300:
            return response
        try:
            body = next(response.iter_raw(MAX_ERROR_BYTES), b"")
        finally:
            response.close()
        return _bounded_refusal(response, body)

    async def guarded_request(self: Any, *args: Any, **kwargs: Any) -> Any:
        if _PUBLIC_ONLY.get():
            kwargs["allow_redirects"] = False
        return await request_aiohttp(self, *args, **kwargs)

    def guarded_requests(self: Any, request: Any, **kwargs: Any) -> Any:
        if _PUBLIC_ONLY.get():
            kwargs["allow_redirects"] = False
        return send_requests(self, request, **kwargs)

    httpx.AsyncClient._send_single_request = guarded_send  # type: ignore[method-assign]
    httpx.Client._send_single_request = guarded_send_blocking  # type: ignore[method-assign]
    aiohttp.ClientSession._request = guarded_request  # type: ignore[method-assign]
    requests.Session.send = guarded_requests  # type: ignore[method-assign]


def _bounded_refusal(response: httpx.Response, body: bytes) -> httpx.Response:
    """``response``, not a success, with only the start of its body and nowhere to go next. A
    compressed body, never asked for, is dropped: it could expand a thousandfold."""
    if response.headers.get("content-encoding", "identity").lower() != "identity":
        body = b""
    dropped = {"location", "content-encoding", "content-length", "transfer-encoding"}
    headers = [(name, value) for name, value in response.headers.items() if name not in dropped]
    bounded = httpx.Response(
        response.status_code, headers=headers, content=body, request=response.request
    )
    bounded.elapsed = response.elapsed
    return bounded


def _guarded_dial(dial: Callable[..., socket.socket]) -> Callable[..., socket.socket]:
    """A blocking ``create_connection`` that, while ``_PUBLIC_ONLY`` is set, connects only to
    the public addresses it resolved."""

    def create_connection(address: tuple[str, int], *args: Any, **kwargs: Any) -> socket.socket:
        host, port = address
        if not _PUBLIC_ONLY.get() or _is_proxy(host, port):
            return dial(address, *args, **kwargs)
        host = host.strip("[]")
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM, proto=socket.IPPROTO_TCP)
        try:
            candidates = _vetted(host, infos)
        except UnsafeURLError as err:
            raise OSError(str(err)) from err
        for candidate in candidates[:-1]:
            try:
                return dial((candidate, port), *args, **kwargs)
            except OSError:
                continue
        return dial((candidates[-1], port), *args, **kwargs)

    return create_connection


@contextmanager
def _public_only() -> Iterator[None]:
    token = _PUBLIC_ONLY.set(True)
    try:
        yield
    finally:
        _PUBLIC_ONLY.reset(token)


@asynccontextmanager
async def public_endpoint(url: str) -> AsyncIterator[Callable[[], AbstractContextManager[None]]]:
    """For the calls made inside: refuse ``url``, or any address connected to, unless public.

    Gives what holds the same guard afterwards: a call that answers with a stream may connect
    only as the stream is read, so each read is made under it too.
    """
    if private_fetch_allowed():
        yield nullcontext
        return
    await resolve_public_target(url)
    _guard_library_clients()
    with _public_only():
        yield _public_only


async def _read_capped(response: httpx.Response, max_bytes: int) -> bytes:
    body = bytearray()
    async for chunk in response.aiter_bytes():
        body.extend(chunk)
        if len(body) > max_bytes:
            return bytes(body[:max_bytes])
    return bytes(body)


def _pinned_request(
    client: httpx.AsyncClient,
    method: str,
    url: str,
    target: ResolvedTarget,
    proxy: str | None,
    *,
    headers: dict[str, str] | None = None,
    content: bytes | None = None,
) -> httpx.Request:
    """A request to the address that was checked. Behind an egress proxy the proxy performs the
    connection (and its own allowlisting), so the address cannot be pinned here."""
    if proxy:
        return client.build_request(method, url, content=content, headers=headers)
    parsed = urlparse(url)
    netloc = f"[{target.address}]" if ":" in target.address else target.address
    if parsed.port:
        netloc = f"{netloc}:{parsed.port}"
    return client.build_request(
        method,
        parsed._replace(netloc=netloc).geturl(),
        content=content,
        headers={**(headers or {}), "Host": parsed.netloc},
        # TLS must still verify the original hostname, not the pinned address.
        extensions={"sni_hostname": target.host},
    )


def _require_host(url: str, allowed_hosts: frozenset[str]) -> None:
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    if parsed.scheme != "https" or host not in allowed_hosts or "@" in parsed.netloc:
        raise UnsafeURLError(f"'{host or url[:80]}' is not a host this file may be read from.")


async def safe_download(
    url: str,
    *,
    allowed_hosts: frozenset[str],
    headers: dict[str, str],
    max_bytes: int,
    timeout_seconds: float = 30.0,
) -> bytes:
    """GET a file with a credential in ``headers``: over https, only from ``allowed_hosts`` (every
    redirect included, so the credential reaches no other), refused past ``max_bytes``."""
    current = url
    proxy = os.getenv(PROXY_ENV, "").strip() or None
    async with httpx.AsyncClient(
        timeout=timeout_seconds, follow_redirects=False, proxy=proxy
    ) as client:
        for _ in range(MAX_REDIRECTS + 1):
            _require_host(current, allowed_hosts)
            target = await resolve_public_target(current)
            request = _pinned_request(client, "GET", current, target, proxy, headers=headers)
            response = await client.send(request, stream=True)
            try:
                if response.is_redirect and "location" in response.headers:
                    current = urljoin(current, response.headers["location"])
                    continue
                response.raise_for_status()
                body = await _read_capped(response, max_bytes + 1)
                if len(body) > max_bytes:
                    raise DownloadTooLargeError(f"The file is over {max_bytes} bytes.")
                return body
            finally:
                await response.aclose()
    raise UnsafeURLError(f"Too many redirects (more than {MAX_REDIRECTS}).")


async def safe_get(
    url: str,
    *,
    headers: dict[str, str] | None = None,
    timeout_seconds: float = 15.0,
    max_bytes: int = MAX_RESPONSE_BYTES,
    allow_host: Callable[[str], bool] | None = None,
) -> tuple[httpx.Response, bytes]:
    """GET ``url`` following redirects manually, vetting every hop.

    ``allow_host`` narrows the fetch further: it must accept the host of every hop.
    Returns the final response (headers/status) and its body, truncated to ``max_bytes``.
    Raises ``UnsafeURLError`` for blocked targets and ``httpx.HTTPError`` for transport errors.
    """
    current = url
    # Every hop is vetted before it is requested.
    proxy = os.getenv(PROXY_ENV, "").strip() or None
    async with httpx.AsyncClient(
        timeout=timeout_seconds, follow_redirects=False, proxy=proxy
    ) as client:
        for _ in range(MAX_REDIRECTS + 1):
            if allow_host is not None and not allow_host(urlparse(current).hostname or ""):
                raise UnsafeURLError("The URL leads to a host that is not allowed here.")
            target = await resolve_public_target(current)
            request = _pinned_request(client, "GET", current, target, proxy, headers=headers)
            response = await client.send(request, stream=True)
            try:
                if response.is_redirect and "location" in response.headers:
                    current = urljoin(current, response.headers["location"])
                    continue
                return response, await _read_capped(response, max_bytes)
            finally:
                await response.aclose()
    raise UnsafeURLError(f"Too many redirects (more than {MAX_REDIRECTS}).")


async def safe_post(
    url: str,
    *,
    content: bytes,
    headers: dict[str, str] | None = None,
    timeout_seconds: float = 10.0,
    max_bytes: int = 4096,
) -> tuple[int, bytes]:
    """POST ``content`` to ``url`` once, to a vetted public address; redirects are not followed
    (a webhook endpoint that redirects is a misconfiguration, or a way to reach elsewhere).

    Returns the status and the start of the body. Raises ``UnsafeURLError`` for blocked targets
    and ``httpx.HTTPError`` for transport errors.
    """
    proxy = os.getenv(PROXY_ENV, "").strip() or None
    target = await resolve_public_target(url)
    async with httpx.AsyncClient(
        timeout=timeout_seconds, follow_redirects=False, proxy=proxy
    ) as client:
        request = _pinned_request(
            client, "POST", url, target, proxy, content=content, headers=headers
        )
        response = await client.send(request, stream=True)
        try:
            return response.status_code, await _read_capped(response, max_bytes)
        finally:
            await response.aclose()
