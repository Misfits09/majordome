"""What a turn's tools may do: plans, artifacts, process ids and command classes."""

from __future__ import annotations

import asyncio
from typing import Any
from unittest.mock import AsyncMock

import pytest
from agent_core.context import ExecutionContext, current_execution_ctx
from agent_core.orchestrator import AsyncReActOrchestrator
from agent_core.permissions import approval_needed, is_read_call, touches_workspace
from agent_core.tools.registry import ToolRegistry
from api.events import AsyncIOEventBus
from api.services.artifacts import InMemoryArtifactStore
from api.services.settings import save_org_config
from api.store import InMemorySessionStore
from api.turns.callbacks import _make_artifact_callbacks
from api.turns.gates import NotTheirsError, answer_approval
from sandbox_driver.fake_driver import FakeSandboxDriver

from specifications.interfaces.agent import APPROVAL_GRANTED_PREFIX
from specifications.interfaces.events import EventType
from specifications.interfaces.session import SessionArtifact
from tests.turn_harness import TurnOutcome, run_turn


@pytest.mark.asyncio
async def test_artifact_callback_event_publish_arity() -> None:
    """C1: Artifact callbacks publish events with single SessionEvent argument (no arity mismatch)."""
    art_store = InMemoryArtifactStore()
    event_bus = AsyncIOEventBus()
    event_bus.publish = AsyncMock(wraps=event_bus.publish)  # type: ignore[method-assign]
    session_id = "sess_c1"

    create_cb, update_cb = _make_artifact_callbacks(art_store, event_bus, session_id)

    art = SessionArtifact(
        id="art_c1",
        session_id=session_id,
        tenant_org_id="org_test",
        title="Test Artifact",
        filename="test.md",
        artifact_type="markdown",
        content="# Hello World",
    )

    # Calling create_cb must not raise TypeError
    saved = await create_cb(art)
    assert saved.id == "art_c1"

    # Verify event was published to the bus with single SessionEvent argument
    event_bus.publish.assert_awaited_once()
    ev = event_bus.publish.call_args[0][0]
    assert ev.event_type == EventType.ARTIFACT_CREATED
    assert ev.session_id == session_id
    assert ev.payload["id"] == "art_c1"

    # Calling update_cb must not raise TypeError
    updated = await update_cb(session_id, "art_c1", "org_test", "# Updated Content")
    assert updated is not None
    assert updated.content == "# Updated Content"

    assert event_bus.publish.await_count == 2
    ev2 = event_bus.publish.call_args[0][0]
    assert ev2.event_type == EventType.ARTIFACT_UPDATED
    assert ev2.payload["version"] == 2


def test_repo_foreach_and_process_stop_classified_as_command() -> None:
    """C2: repo_foreach and process_stop are commands (not reads) and touch workspace."""
    # repo_foreach
    assert not is_read_call("repo_foreach", {"command": "ls"})
    assert approval_needed("ask", "repo_foreach", {"command": "echo 1"}) is not None
    assert approval_needed("auto_edit", "repo_foreach", {"command": "echo 1"}) is not None
    assert touches_workspace("repo_foreach", {"command": "ls"})

    # process_stop
    assert not is_read_call("process_stop", {"process_id": "p123"})
    assert approval_needed("ask", "process_stop", {"process_id": "p123"}) is not None
    assert approval_needed("auto_edit", "process_stop", {"process_id": "p123"}) is not None

    assert not is_read_call("process_stop", {"process_id": "p123"})
    assert approval_needed("ask", "process_stop", {"process_id": "p123"}) is not None


@pytest.mark.asyncio
async def test_exit_plan_mode_only_clears_on_approval() -> None:
    """C3: exit_plan_mode does not clear plan mode until approval is actually granted."""
    driver = FakeSandboxDriver()
    registry = ToolRegistry(driver=driver, session_id="sess_c3")

    ctx = ExecutionContext(
        session_id="sess_c3",
        event_queue=asyncio.Queue(),
        parent_model="test-model",
    )
    ctx.plan_mode = True
    token = current_execution_ctx.set(ctx)

    try:
        # Case 1: No approval channel -> blocked, plan_mode stays True
        res_no_approval = await registry.call_tool("exit_plan_mode", {"summary": "My Plan"})
        assert "Blocked" in res_no_approval
        assert ctx.plan_mode is True

        # Case 2: Rejected by user -> plan_mode stays True
        async def _reject(action: str, summary: str, risk: str) -> str:
            return "Plan rejected: insufficient tests."

        registry.set_approval_callback(_reject)
        res_rejected = await registry.call_tool("exit_plan_mode", {"summary": "My Plan"})
        assert "Plan approval rejected" in res_rejected
        assert ctx.plan_mode is True

        # Case 3: Approved by user -> plan_mode is cleared
        async def _approve(action: str, summary: str, risk: str) -> str:
            return f"{APPROVAL_GRANTED_PREFIX}: looks good to go"

        registry.set_approval_callback(_approve)
        res_approved = await registry.call_tool("exit_plan_mode", {"summary": "My Plan"})
        assert "Plan approved" in res_approved
        assert ctx.plan_mode is False
    finally:
        current_execution_ctx.reset(token)


async def _plan_turn(
    org: str, decided_by: str, metadata: dict[str, Any] | None = None
) -> tuple[TurnOutcome, list[str]]:
    """A turn that presents a plan and then writes, with ``decided_by`` clicking a plain yes."""
    bus, store = AsyncIOEventBus(), InMemorySessionStore()
    orchestrators: list[AsyncReActOrchestrator] = []
    refusals: list[str] = []

    async def click() -> None:
        session_id = f"session_{org}"
        while True:
            await asyncio.sleep(0.01)
            asked = [
                e
                for e in bus.replay_since(session_id, 0)[0]
                if e.event_type is EventType.APPROVAL_REQUIRED
            ]
            if asked:
                break
        action_id = asked[0].payload["action_id"]
        gate = {
            "orchestrator": orchestrators[0],
            "session_store": store,
            "event_bus": bus,
            "db_mgr": None,
            "org_id": org,
            "session_id": session_id,
            "action_id": action_id,
        }
        try:
            await answer_approval(**gate, approved=True, decided_by=decided_by)
        except NotTheirsError as err:
            refusals.append(str(err))
            await answer_approval(**gate, approved=False, decided_by="u1")

    clicking = asyncio.create_task(click())
    driver = FakeSandboxDriver()
    outcome = await run_turn(
        org,
        script=[
            ("enter_plan_mode", {}),
            ("exit_plan_mode", {"summary": "Write the file."}),
            ("file_write", {"path": "x.txt", "content": "changed"}),
        ],
        metadata=metadata,
        driver=driver,
        store=store,
        bus=bus,
        on_orchestrator=orchestrators.append,
    )
    await asyncio.wait_for(clicking, 5)
    return outcome, refusals


def _wrote(outcome: TurnOutcome) -> bool:
    return any("x.txt" in files for files in outcome.driver._files.values())


async def test_a_plain_yes_never_lifts_a_locked_read_only_mode() -> None:
    await save_org_config(
        None, "org_plan_lock", "user_preferences", {"permission_mode": "plan"}, ["permission_mode"]
    )

    outcome, refusals = await _plan_turn("org_plan_lock", "u1")

    assert refusals and "locked" in refusals[0]
    assert not _wrote(outcome)


async def test_only_the_owner_or_an_administrator_approves_a_plan_by_button() -> None:
    outcome, refusals = await _plan_turn("org_plan_other", "someone_else")

    assert refusals and "owner or an administrator" in refusals[0]
    assert not _wrote(outcome)


async def test_the_owners_yes_leaves_their_read_only_session_in_their_own_mode() -> None:
    await save_org_config(
        None, "org_plan_owner", "user_preferences", {"permission_mode": "auto"}, []
    )

    outcome, refusals = await _plan_turn("org_plan_owner", "u1", {"permission_mode": "plan"})

    assert not refusals
    assert _wrote(outcome)
    assert outcome.session.metadata["permission_mode"] == "auto"


async def test_a_plan_is_never_approved_by_policy() -> None:
    await save_org_config(
        None, "org_plan_auto", "governance", {"approval_policy": {"auto_approve": ["medium"]}}, []
    )

    outcome, _ = await _plan_turn("org_plan_auto", "u1")

    asked = outcome.events_of("approval_required")
    assert asked and asked[0].payload["policy_decision"] == "require_human"
