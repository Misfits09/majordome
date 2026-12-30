"""Installations that share a Docker host each manage their own sandboxes."""

from __future__ import annotations

import time
from collections.abc import Sequence

import pytest
from sandbox_driver.docker_driver import DockerSandboxDriver
from sandbox_driver.docker_egress import (
    GATE_LABEL,
    INSTALLATION_LABEL,
    NETWORK_LABEL,
    POLICY_LABEL,
    PROXY_LABEL,
)

from specifications.interfaces.sandbox import SandboxStatus, WorkspaceSpec
from tests.support.docker_host import DockerHost, DockerThing

IDLE = 100_000.0


def _driver(host: DockerHost, installation: str) -> DockerSandboxDriver:
    driver = DockerSandboxDriver(client=host)  # type: ignore[arg-type]
    driver.installation_id = installation
    driver.inactivity_cleanup_seconds = 1.0
    return driver


async def _start(driver: DockerSandboxDriver, session: str, allow: Sequence[str] = ()) -> None:
    await driver.ensure_workspace(
        WorkspaceSpec(session, "o", "u", "img", egress_allowlist=list(allow))
    )
    await driver.start_sandbox(session)


async def _sweeps(driver: DockerSandboxDriver, live: set[str]) -> None:
    """Two sweeps, the second long after every sandbox it follows was last used."""

    async def is_live(session_ids: Sequence[str]) -> set[str]:
        return live & set(session_ids)

    await driver.reconcile_inactivity(is_live=is_live)
    for session in driver._last_activity:
        driver._last_activity[session] = time.time() - IDLE
    await driver.reconcile_inactivity(is_live=is_live)


async def test_a_sweep_touches_nothing_of_another_installation() -> None:
    host = DockerHost()
    ours, theirs = _driver(host, "ours"), _driver(host, "theirs")
    await _start(ours, "a", ["pypi.org"])
    await _start(theirs, "b", ["pypi.org"])
    proxies = {
        c.labels[INSTALLATION_LABEL]: c for c in host.containers.list({"label": PROXY_LABEL})
    }
    assert set(proxies) == {"ours", "theirs"}, "a proxy each, for the same rules"

    restarted = _driver(host, "ours")
    await _sweeps(restarted, live={"a"})
    assert await ours.get_status("a") == SandboxStatus.HIBERNATED
    assert await theirs.get_status("b") == SandboxStatus.RUNNING

    # Theirs sleeps too: its workspace and its now unused proxy are still its own to remove.
    await theirs.hibernate_sandbox("b")
    await _sweeps(restarted, live=set())
    assert "sandbox_vol_a" not in host.volumes.things, "its session is gone"
    assert "sandbox_vol_b" in host.volumes.things
    assert [c.labels[INSTALLATION_LABEL] for c in host.containers.list({"label": PROXY_LABEL})] == [
        "theirs"
    ]


@pytest.mark.parametrize("made_by", ["", "before-a-database-restore"])
async def test_sandboxes_made_without_this_name_are_taken_up_when_their_session_is_here(
    made_by: str,
) -> None:
    host = DockerHost()
    earlier = _driver(host, made_by)
    for session in ("known", "unknown"):
        await _start(earlier, session)

    async def failing(_: Sequence[str]) -> set[str]:
        raise ConnectionError("no database")

    driver = _driver(host, "ours")
    await driver.adopt_existing_sandboxes(failing)
    assert driver._last_activity == {}, "nothing is taken up on a guess"

    await _sweeps(driver, live={"known"})
    assert await earlier.get_status("known") == SandboxStatus.HIBERNATED
    assert await earlier.get_status("unknown") == SandboxStatus.RUNNING
    assert {"sandbox_vol_known", "sandbox_vol_unknown"} <= set(host.volumes.things)


async def test_unnamed_proxies_and_gates_go_only_when_old_and_unused() -> None:
    host = DockerHost()
    shelf = host.containers.things
    DockerThing(shelf, "used", {PROXY_LABEL: "p1"})
    DockerThing(shelf, "sandbox", {POLICY_LABEL: "p1", "majordome.session.id": "s"})
    DockerThing(shelf, "old", {PROXY_LABEL: "p2"})
    DockerThing(shelf, "new", {PROXY_LABEL: "p3"}).attrs["Created"] = time.strftime(
        "%Y-%m-%dT%H:%M:%S.0Z", time.gmtime()
    )
    DockerThing(shelf, "gate", {GATE_LABEL: "gone", NETWORK_LABEL: "n"})
    DockerThing(
        shelf, "their-gate", {GATE_LABEL: "gone", NETWORK_LABEL: "n", INSTALLATION_LABEL: "theirs"}
    )
    await _driver(host, "ours").reconcile_inactivity()
    assert set(shelf) == {"used", "sandbox", "new", "their-gate"}
