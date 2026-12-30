"""A Docker sandbox in use is neither replaced nor cut off, unless its new rules are stricter."""

from __future__ import annotations

from dataclasses import replace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from sandbox_driver.docker_driver import DockerSandboxDriver
from sandbox_driver.exceptions import SandboxError
from sandbox_driver.sandbox_use import SandboxUse

from specifications.interfaces.sandbox import WorkspaceSpec
from tests.support.docker_host import DockerHost, DockerThing

SPEC = WorkspaceSpec("s", "o", "u", "img:1")


@pytest.fixture
def use(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    """What runs in the sandbox: a command, until a test says otherwise."""
    answer = AsyncMock(return_value=SandboxUse(commands=True))
    monkeypatch.setattr("sandbox_driver.replacement.sandbox_use", answer)
    return answer


async def _ask(host: DockerHost, **wanted: Any) -> tuple[DockerSandboxDriver, DockerThing]:
    """A session's request, as another process of the platform makes it."""
    driver = DockerSandboxDriver(client=host)  # type: ignore[arg-type]
    await driver.ensure_workspace(replace(SPEC, **wanted))
    await driver.start_sandbox("s")
    return driver, host.containers.get("sandbox_ctr_s")


PUBLIC: dict[str, Any] = {"block_internal_subnets": True}


def _listed(*hosts: str) -> dict[str, Any]:
    return {"block_internal_subnets": True, "egress_allowlist": list(hosts)}


@pytest.mark.parametrize(
    ("before", "after", "is_closed"),
    [
        (PUBLIC, PUBLIC, False),
        (_listed("a.org"), PUBLIC, False),
        (_listed("a.org"), _listed("A.org ", "b.org"), False),
        (_listed("a.org", "b.org"), _listed("b.org"), True),
        (PUBLIC, _listed("a.org"), True),
        ({}, _listed("a.org"), True),
        ({}, {}, False),
    ],
)
async def test_only_stricter_rules_close_the_network_of_a_sandbox_in_use(
    use: AsyncMock, before: dict[str, Any], after: dict[str, Any], is_closed: bool
) -> None:
    host = DockerHost()
    _, made = await _ask(host, **before)
    gate = host.containers.get("sandbox_net_s")

    for _ in range(2):
        driver, sandbox = await _ask(host, **after, container_image="img:2")
        assert sandbox is made, "a command runs in it"
        assert "specification" in driver.pending_changes("s")
        assert gate.new_rules.get("closed") is (True if is_closed else None)

    use.return_value = SandboxUse()
    await driver.start_sandbox("s")
    assert host.containers.get("sandbox_ctr_s") is not made
    assert host.containers.get("sandbox_net_s").new_rules == {}
    assert driver.pending_changes("s") == frozenset()


async def test_harness_tools_never_end_what_runs_in_a_sandbox(use: AsyncMock) -> None:
    host = DockerHost()
    _, made = await _ask(host)
    for _ in range(2):
        with pytest.raises(SandboxError, match="stop what runs there"):
            await _ask(host, harness_tools="tools:1", egress_allowlist=["a.org"])
    assert host.containers.get("sandbox_ctr_s") is made
    assert host.containers.get("sandbox_net_s").new_rules["closed"], "its rules do not wait"

    use.return_value = SandboxUse()
    _, with_tools = await _ask(host, harness_tools="tools:1")
    assert with_tools is not made

    # A release with other tools: the CLI goes on with those it has.
    use.return_value = SandboxUse(processes=True)
    driver, sandbox = await _ask(host, harness_tools="tools:2")
    assert sandbox is with_tools and driver.pending_changes("s") == {"specification"}
