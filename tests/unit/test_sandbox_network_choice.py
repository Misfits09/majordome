"""The network access an organization or a mission chooses reaches the sandbox."""

from __future__ import annotations

from dataclasses import replace
from types import SimpleNamespace
from typing import Any, cast

import pytest
from api.events import AsyncIOEventBus
from api.models import SubagentConfigModel
from api.routers.fork import router as fork_router
from api.services.audit import EgressPolicy
from api.services.mission_pre_checks import pre_check_step
from api.services.sandbox_network import (
    APPLIED_NETWORK_KEY,
    NOTHING_ALLOWED,
    TRUSTED_REGISTRIES,
)
from api.services.session_support import ACTIVE_REPOSITORY_KEY
from api.services.settings import save_org_config
from api.services.subagents import save_subagent_config
from api.store import InMemorySessionStore
from api.turns.provisioning import provision_session_sandbox
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sandbox_driver.fake_driver import FakeSandboxDriver
from turn_harness import run_turn

from specifications.interfaces.automation import Mission, PreCheck, TriggerEvent
from specifications.interfaces.sandbox import ExecResult

ECHO = ("bash_exec", {"command": "echo hello"})
TRUSTED = {"network_access": "trusted"}


async def _governance(org: str, **values: object) -> None:
    await save_org_config(None, org, "governance", dict(values), [])


async def _allowlist(org: str, metadata: dict[str, Any] | None = None) -> list[str]:
    outcome = await run_turn(org, script=[ECHO], metadata=metadata)
    return outcome.driver._specs[f"session_{org}"].egress_allowlist


@pytest.mark.setting("governance.network_access")
async def test_the_trusted_preset_narrows_the_organizations_sandboxes() -> None:
    assert await _allowlist("net_open") == []

    await _governance("net_trusted", network_access="trusted", egress_allowlist=["docs.example"])
    allowed = await _allowlist("net_trusted")

    assert {*TRUSTED_REGISTRIES, "github.com", "codeload.github.com", "docs.example"} <= set(
        allowed
    )


async def test_a_mission_narrows_its_sessions_but_never_widens_the_organizations_list() -> None:
    assert "pypi.org" in await _allowlist("net_mission", metadata=TRUSTED)

    await _governance("net_listed", egress_allowlist=["docs.example"])
    assert await _allowlist("net_listed", metadata=TRUSTED) == [NOTHING_ALLOWED], "not open"


async def test_a_missions_preset_under_an_organizations_list_keeps_what_is_on_both() -> None:
    listed = ["*.PythonHosted.org", "pypi.org", "*.example.com", "203.0.113.0/24"]
    await _governance("net_both", egress_allowlist=listed)

    assert await _allowlist("net_both", metadata=TRUSTED) == ["pypi.org", "files.pythonhosted.org"]


async def test_a_running_sandbox_is_provisioned_again_when_the_choice_changes() -> None:
    org = "net_changed"
    store, driver = InMemorySessionStore(), FakeSandboxDriver()
    await run_turn(org, script=[ECHO], store=store, driver=driver)
    assert driver._specs[f"session_{org}"].egress_allowlist == []

    await _governance(org, network_access="trusted")
    await run_turn(org, script=[ECHO], store=store, driver=driver)

    assert "pypi.org" in driver._specs[f"session_{org}"].egress_allowlist


async def test_a_fork_is_seeded_under_the_rules_its_turns_will_have() -> None:
    """Its workspace exists before any turn provisions it: it must not be an open one."""
    org = "net_fork"
    store, driver = InMemorySessionStore(), FakeSandboxDriver()
    await _governance(org, block_internal_subnets=True)
    await run_turn(org, script=[ECHO], store=store, driver=driver, metadata=TRUSTED)
    app = FastAPI()
    app.state.session_store, app.state.sandbox_driver = store, driver
    app.state.event_bus = AsyncIOEventBus()
    app.include_router(fork_router)
    owner = (await store.get_session(f"session_{org}")).tenant_user_id
    headers = {"X-Tenant-Org-Id": org, "X-Tenant-User-Id": owner, "X-User-Role": "developer"}

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        reply = await client.post(f"/v1/sessions/session_{org}/fork", json={}, headers=headers)

    assert reply.status_code == 200, reply.text
    parent, fork = (driver._specs[s] for s in (f"session_{org}", reply.json()["session_id"]))
    assert "pypi.org" in fork.egress_allowlist
    assert replace(fork, session_id=parent.session_id) == parent
    metadata = (await store.get_session(fork.session_id)).metadata
    assert APPLIED_NETWORK_KEY not in metadata, "that is the parent's running sandbox"


async def test_a_range_the_operator_closes_again_is_not_left_to_a_running_sandbox(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    org = "net_closed"
    store, driver = InMemorySessionStore(), FakeSandboxDriver()
    monkeypatch.setenv("MAJORDOME_SANDBOX_ALLOWED_INTERNAL_CIDRS", "10.20.0.0/16")
    await run_turn(org, script=[ECHO], store=store, driver=driver)
    driver._specs.clear()

    monkeypatch.delenv("MAJORDOME_SANDBOX_ALLOWED_INTERNAL_CIDRS")
    await run_turn(org, script=[ECHO], store=store, driver=driver)

    assert f"session_{org}" in driver._specs, "the driver was asked again"


async def test_the_sandbox_of_a_missions_pre_checks_is_narrowed_too() -> None:
    mission = Mission(
        id="m1",
        org_id="net_checks",
        name="Gate",
        instructions="Check it.",
        network_access="trusted",
        pre_checks=(PreCheck("lint", "true"),),
    )
    event = TriggerEvent(source="github_pr", repository="acme/app", number=7, head_sha="abc1234")
    store, driver = InMemorySessionStore(), FakeSandboxDriver()
    app = SimpleNamespace(state=SimpleNamespace(session_store=store, db_manager=None))
    seen: list[str] = []

    async def ensure_sandbox(sandbox_id: str) -> None:
        await provision_session_sandbox(
            store=store,
            driver=driver,
            event_bus=AsyncIOEventBus(),
            db_mgr=None,
            git_engine=None,
            session_id=sandbox_id,
            binding=SimpleNamespace(
                sandbox_id="",
                policy=SimpleNamespace(
                    attribution=SimpleNamespace(requester_user_id=None, team_id=None)
                ),
            ),
            egress=EgressPolicy(),
            fallback_user="u1",
            fallback_org="net_checks",
        )
        seen.extend(driver._specs[sandbox_id].egress_allowlist)

    step = pre_check_step(cast(FastAPI, app), mission, event, "run1")
    assert step is not None
    await step(driver, ensure_sandbox, "session_of_the_run")

    assert "pypi.org" in seen


async def test_a_subagents_own_sandbox_keeps_the_missions_choice_and_starts_once() -> None:
    """Its tools bring up a sandbox no session record describes: it must stay the narrowed one."""
    org = "net_child"
    await save_subagent_config(
        None,
        org,
        SubagentConfigModel(
            id="builder",
            name="Builder",
            role_title="Builder",
            description="Builds.",
            system_prompt="You build.",
            whitelisted_tools=["bash_exec"],
            isolation="sandbox",
        ),
    )
    ran: list[tuple[str, list[str]]] = []
    starts: list[str] = []

    class Driver(FakeSandboxDriver):
        async def start_sandbox(self, session_id: str) -> None:
            starts.append(session_id)
            await super().start_sandbox(session_id)

        async def exec_command(self, session_id: str, command: str, *a: Any, **k: Any) -> Any:
            if "child-step" in command:
                ran.append((session_id, self._specs[session_id].egress_allowlist))
            elif command.startswith("git "):  # the child's branch: git is not what is tested
                return ExecResult(exit_code=0, stdout="", stderr="", duration_ms=1)
            return await super().exec_command(session_id, command, *a, **k)

    await run_turn(
        org,
        steps=[
            ("call", "delegate_subagent", {"role": "builder", "task": "Build it"}),
            ("call", "bash_exec", {"command": "echo child-step 1"}),
            ("call", "bash_exec", {"command": "echo child-step 2"}),
            ("call", "bash_exec", {"command": "echo child-step 3"}),
            ("say", "Built."),
            ("say", "Done."),
        ],
        metadata={**TRUSTED, ACTIVE_REPOSITORY_KEY: "app"},
        driver=Driver(),
    )

    child = f"session_{org}--"
    assert [s.startswith(child) for s, _ in ran] == [True] * 3
    assert all("pypi.org" in allowed for _, allowed in ran), "never an open one"
    # Once as it is created, once with the credentials its first tool brings; not at each tool.
    assert len([s for s in starts if s.startswith(child)]) == 2
