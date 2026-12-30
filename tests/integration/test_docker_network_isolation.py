"""What a real Docker sandbox can and cannot connect to."""

from __future__ import annotations

import asyncio
import os
import uuid
from collections.abc import AsyncIterator
from dataclasses import replace
from typing import Any
from urllib.parse import urlsplit

import docker
import pytest
from sandbox_driver import docker_egress
from sandbox_driver.docker_driver import DockerSandboxDriver
from sandbox_driver.network_rules import ALLOWED_INTERNAL_ENV

from specifications.interfaces.sandbox import WorkspaceSpec

IMAGE = "python:3.12-slim"
# Names everything this test creates on the daemon.
PREFIX = os.getenv("MAJORDOME_TEST_CONTAINER_PREFIX", "majordome-nettest")
RUN = uuid.uuid4().hex[:6]


class _NamedDriver(DockerSandboxDriver):
    def _get_volume_name(self, session_id: str) -> str:
        return f"{PREFIX}-{session_id}-vol"

    def _get_container_name(self, session_id: str) -> str:
        return f"{PREFIX}-{session_id}"

    def _get_gate_name(self, session_id: str) -> str:
        return f"{PREFIX}-{session_id}-net"


class _Lab:
    """Two services on the Docker host (one of them the platform's gateway) and sandboxes."""

    def __init__(self) -> None:
        self.client = docker.from_env()
        self.driver = _NamedDriver(client=self.client, default_image=IMAGE)
        self.sessions: list[str] = []
        self.gateway_port = 20000 + int(RUN, 16) % 20000
        self.other_port = self.gateway_port + 1

    def serve_on_host(self) -> None:
        for port in (self.gateway_port, self.other_port):
            self.client.containers.run(
                IMAGE,
                name=f"{PREFIX}-host-{port}-{RUN}",
                command=["python", "-m", "http.server", str(port)],
                network_mode="host",
                detach=True,
            )

    async def sandbox(self, name: str, **spec: object) -> str:
        session_id = f"{name}-{RUN}"
        self.sessions.append(session_id)
        await self.driver.ensure_workspace(
            WorkspaceSpec(
                session_id=session_id,
                tenant_org_id="o",
                tenant_user_id="u",
                container_image=IMAGE,
                platform_endpoints=[f"host.docker.internal:{self.gateway_port}"],
                **spec,  # type: ignore[arg-type]
            )
        )
        await self.driver.start_sandbox(session_id)
        return session_id

    async def connects(self, session_id: str, host: str, port: int) -> bool:
        script = f"import socket; socket.create_connection(('{host}', {port}), 6)"
        result = await self.driver.exec_command(
            session_id, f'python -c "{script}"', timeout_seconds=20
        )
        return result.exit_code == 0

    async def fetches(self, session_id: str, url: str) -> bool:
        script = f"import urllib.request; urllib.request.urlopen('{url}', timeout=15)"
        result = await self.driver.exec_command(
            session_id, f'python -c "{script}"', timeout_seconds=30
        )
        return result.exit_code == 0

    def address_of(self, session_id: str) -> str:
        gate = self.client.containers.get(self.driver._get_gate_name(session_id))
        return next(iter(gate.attrs["NetworkSettings"]["Networks"].values()))["IPAddress"]

    def proxy_of(self, session_id: str) -> tuple[str, int]:
        sandbox = self.client.containers.get(self.driver._get_container_name(session_id))
        environment = dict(entry.split("=", 1) for entry in sandbox.attrs["Config"]["Env"])
        url = urlsplit(environment["HTTP_PROXY"])
        return str(url.hostname), int(url.port or 0)

    async def close(self) -> None:
        for session_id in self.sessions:
            await self.driver.destroy_workspace(session_id)
        leftovers = self.client.containers.list(all=True, filters={"name": f"{PREFIX}-"})
        for container in leftovers:
            if container.name.endswith(RUN):
                container.remove(force=True)
        for network in self.client.networks.list(names=[f"{PREFIX}-egress-{RUN}"]):
            network.remove()


@pytest.fixture
async def lab(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[_Lab]:
    monkeypatch.setattr(docker_egress, "INTERNAL_NETWORK", f"{PREFIX}-egress-{RUN}")
    monkeypatch.setattr(docker_egress, "proxy_name", lambda policy: f"{PREFIX}-{policy}-{RUN}")
    monkeypatch.delenv(ALLOWED_INTERNAL_ENV, raising=False)
    lab = _Lab()
    try:
        await asyncio.to_thread(lab.serve_on_host)
        yield lab
    finally:
        await lab.close()


async def test_an_open_sandbox_reaches_the_internet_and_the_gateway_but_nothing_internal(
    lab: _Lab, monkeypatch: pytest.MonkeyPatch
) -> None:
    first = await lab.sandbox("first")
    second = await lab.sandbox("second")
    await lab.driver.exec_command(
        first, "nohup python -m http.server 8123 >/dev/null 2>&1 & sleep 1", timeout_seconds=20
    )
    bridge = lab.client.networks.get("bridge").attrs["IPAM"]["Config"][0]["Gateway"]

    assert await lab.connects(first, "127.0.0.1", 8123), "its own service"
    assert await lab.connects(second, "host.docker.internal", lab.gateway_port), "the gateway"
    assert await lab.fetches(second, "https://pypi.org/simple/pip/"), "the Internet, directly"
    assert not await lab.connects(second, lab.address_of(first), 8123), "another sandbox"
    assert not await lab.connects(second, "host.docker.internal", lab.other_port), "the host"
    assert not await lab.connects(second, bridge, lab.other_port), "the host's bridge address"
    assert not await lab.connects(second, "169.254.169.254", 80), "cloud metadata"

    # The operator opens the bridge's address: the switch back, and a new sandbox to apply it.
    monkeypatch.setenv(ALLOWED_INTERNAL_ENV, f"{bridge}/32")
    opened = await lab.sandbox("opened")
    assert await lab.connects(opened, bridge, lab.other_port)


async def test_a_restricted_sandbox_reaches_only_what_its_proxy_allows(lab: _Lab) -> None:
    session = await lab.sandbox("listed", egress_allowlist=["pypi.org"])
    pools = lab.client.networks.get(docker_egress.INTERNAL_NETWORK).attrs["IPAM"]["Config"]
    internal_gateway = pools[0]["Gateway"]

    assert await lab.fetches(session, "https://pypi.org/simple/pip/")
    assert await lab.fetches(session, f"http://host.docker.internal:{lab.gateway_port}/")
    assert not await lab.fetches(session, "https://example.com/")
    assert not await lab.connects(session, "pypi.org", 443), "no route but the proxy"
    assert not await lab.connects(session, internal_gateway, lab.other_port), "the Docker host"


async def test_a_restricted_sandbox_cannot_borrow_another_policys_proxy(lab: _Lab) -> None:
    narrow = await lab.sandbox("narrow", egress_allowlist=["example.com"])
    wide = await lab.sandbox("wide", egress_allowlist=["pypi.org"])
    name, port = lab.proxy_of(wide)
    networks = lab.client.containers.get(name).attrs["NetworkSettings"]["Networks"]
    address = networks[docker_egress.INTERNAL_NETWORK]["IPAddress"]

    assert await lab.fetches(narrow, "https://example.com/"), "its own proxy"
    assert await lab.fetches(wide, "https://pypi.org/simple/pip/")
    assert not await lab.connects(narrow, address, port), "another policy's proxy"


async def test_an_alpine_proxy_image_still_gives_every_sandbox_its_firewall(
    lab: _Lab, monkeypatch: pytest.MonkeyPatch
) -> None:
    # An operator's own proxy image is also the base the firewall image is built on.
    monkeypatch.setenv("MAJORDOME_EGRESS_PROXY_IMAGE", "python:3.12-alpine")

    session = await lab.sandbox("alpine")

    assert await lab.fetches(session, "https://pypi.org/simple/pip/")
    assert await lab.connects(session, "host.docker.internal", lab.gateway_port), "the gateway"
    assert not await lab.connects(session, "host.docker.internal", lab.other_port), "the host"


async def test_a_sandbox_in_use_takes_stricter_rules_at_once_and_new_ones_when_it_is_free(
    lab: _Lab,
) -> None:
    session = await lab.sandbox("busy")
    spec = lab.driver._specs[session]
    started = lab.driver._sync_get_container(session).id
    index = "https://pypi.org/simple/pip/"
    left = "setsid sh -c 'echo $$ >/tmp/left; exec sleep 600' >/dev/null 2>&1 & echo kept >/workspace/f"
    await lab.driver.exec_command(session, left)
    # A connection opened under the old rules must not outlive them.
    talk = (
        "import socket,time;s=socket.create_connection(('pypi.org',80),10);time.sleep(12);"
        "s.settimeout(5);s.sendall(b'GET / HTTP/1.0\\r\\n\\r\\n');print('answer', len(s.recv(9)))"
    )
    talking = asyncio.create_task(lab.driver.exec_command(session, f'python3 -c "{talk}"'))
    await asyncio.sleep(4)

    async def ask(**rules: Any) -> str:
        await lab.driver.ensure_workspace(replace(spec, **rules))
        await lab.driver.start_sandbox(session)
        return str(lab.driver._sync_get_container(session).id)

    assert await ask(egress_allowlist=["pypi.org"]) == started
    assert lab.driver.pending_changes(session) == {"network"}
    assert "answer" not in (await talking).stdout
    assert not await lab.fetches(session, index), "closed: it was not started with a proxy"
    assert await lab.connects(session, "host.docker.internal", lab.gateway_port), "the gateway"

    # Another process of the platform finds the rules replaced, and opens them again in place.
    other = type(lab.driver)(default_image=lab.driver.default_image)
    await other.ensure_workspace(spec)
    await other.start_sandbox(session)
    assert other._sync_get_container(session).id == started
    assert other.pending_changes(session) == frozenset()
    assert await lab.fetches(session, index)

    assert await ask(egress_allowlist=["pypi.org"], container_image=spec.container_image) == started
    await lab.driver.exec_command(session, "kill $(cat /tmp/left)")
    assert await ask(egress_allowlist=["pypi.org"]) != started
    assert await lab.fetches(session, index), "through its proxy"
    assert (await lab.driver.exec_command(session, "cat /workspace/f")).stdout.strip() == "kept"
