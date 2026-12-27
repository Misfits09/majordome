"""A running sandbox is replaced when the session asks for another one.

Choosing a harness agent, another sandbox type or new limits used to change nothing until the
sandbox had been idle long enough to be paused.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

from api.services.audit import EgressPolicy
from api.services.settings import save_org_config
from api.store import InMemorySessionStore
from api.turns.provisioning import provision_session_sandbox
from config_engine.sandbox_images import HARNESS_TOOLS_IMAGE
from sandbox_driver.fake_driver import FakeSandboxDriver

from specifications.interfaces.session import SessionRecord
from tests.turn_harness import run_turn


def _binding(harness: str = "") -> Any:
    chosen = SimpleNamespace(kind=harness, host="sandbox") if harness else None
    return SimpleNamespace(
        sandbox_id="",
        policy=SimpleNamespace(
            attribution=SimpleNamespace(requester_user_id=None, team_id=None), harness=chosen
        ),
    )


async def test_choosing_a_harness_agent_replaces_the_running_sandbox() -> None:
    org = "spec_harness"
    store, driver = InMemorySessionStore(), FakeSandboxDriver()
    await store.create_session(
        SessionRecord(session_id="s1", tenant_org_id=org, tenant_user_id="u1", title="t")
    )
    driver.ensure_workspace = AsyncMock(wraps=driver.ensure_workspace)  # type: ignore[method-assign]

    async def provision(harness: str = "", check: bool = True) -> Any:
        await provision_session_sandbox(
            store=store,
            driver=driver,
            event_bus=AsyncMock(),
            db_mgr=None,
            git_engine=None,
            session_id="s1",
            binding=_binding(harness),
            egress=EgressPolicy(allowed_cidrs=["pypi.org"]),
            check_specification=check,
        )
        return driver.ensure_workspace.call_args.args[0]

    assert (await provision()).harness_tools == ""

    # Within a turn the running sandbox stays, whatever changes meanwhile.
    assert (await provision("claude_code", check=False)).harness_tools == ""

    spec = await provision("claude_code")
    assert spec.harness_tools == HARNESS_TOOLS_IMAGE
    assert "api.anthropic.com" in spec.egress_allowlist

    provisioned = driver.ensure_workspace.await_count
    await provision("claude_code")
    assert driver.ensure_workspace.await_count == provisioned

    # Back to the built-in agent: the vendor's hosts close again.
    spec = await provision()
    assert spec.harness_tools == "" and spec.egress_allowlist == ["pypi.org"]


async def test_going_back_to_the_built_in_agent_keeps_a_sandbox_with_open_access() -> None:
    store, driver = InMemorySessionStore(), FakeSandboxDriver()
    await store.create_session(
        SessionRecord(session_id="s2", tenant_org_id="spec_open", tenant_user_id="u1", title="t")
    )
    driver.ensure_workspace = AsyncMock(wraps=driver.ensure_workspace)  # type: ignore[method-assign]

    async def provision(harness: str = "") -> None:
        await provision_session_sandbox(
            store=store,
            driver=driver,
            event_bus=AsyncMock(),
            db_mgr=None,
            git_engine=None,
            session_id="s2",
            binding=_binding(harness),
            egress=EgressPolicy(),
            check_specification=True,
        )

    await provision("claude_code")
    # Its dev servers and background commands live on, and as the two agents take turns.
    for harness in ("", "claude_code", ""):
        await provision(harness)
    assert driver.ensure_workspace.await_count == 1


async def test_the_next_turn_applies_limits_changed_while_the_sandbox_ran() -> None:
    org = "spec_turns"
    store, driver = InMemorySessionStore(), FakeSandboxDriver()
    script = [("bash_exec", {"command": "true"})]
    await save_org_config(None, org, "sandboxes", {"cpu_limit": 1.0}, [])
    await run_turn(org, script=list(script), store=store, driver=driver)
    assert driver._specs[f"session_{org}"].resources.cpu_cores == 1.0

    await save_org_config(None, org, "sandboxes", {"cpu_limit": 3.0}, [])
    await run_turn(org, script=list(script), store=store, driver=driver)
    assert driver._specs[f"session_{org}"].resources.cpu_cores == 3.0
