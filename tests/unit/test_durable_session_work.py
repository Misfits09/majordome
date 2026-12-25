"""Work that outlives a turn: waits, goals, artifacts, rewinds and forks."""

from __future__ import annotations

import asyncio
import shlex
import time
from unittest.mock import AsyncMock, MagicMock

import pytest
from agent_core.tools.lsp import _build_diagnostic_command, _resolve_binary, run_diagnostics_on_file
from agent_core.tools.processes import is_valid_id
from api.auth.context import RequestContext
from api.bootstrap.chat import _follow_sessions
from api.events import AsyncIOEventBus
from api.routers.fork import ForkSessionRequest, RewindSessionRequest, fork_session, rewind_session
from api.services.artifacts import MAX_ARTIFACT_CONTENT_CHARS, InMemoryArtifactStore
from api.services.goals import InMemoryGoalStore
from api.services.session_updates import publish_session_update
from api.services.waits import InMemoryWaitStore, SessionWait, claim_due_waits
from api.store import InMemorySessionStore
from fastapi import HTTPException
from sandbox_driver.fake_driver import FakeSandboxDriver

from specifications.interfaces.sandbox import SandboxStatus
from specifications.interfaces.session import (
    GoalStatus,
    SessionArtifact,
    SessionGoal,
    SessionRecord,
    SessionSource,
)


@pytest.mark.asyncio
async def test_durable_waits_and_claim_due() -> None:
    """H1: Wait store registers waits and claim_due atomically claims only expired waits."""
    store = InMemoryWaitStore()
    now = int(time.time())

    w_due = SessionWait(
        id="wait_due",
        session_id="s1",
        tenant_org_id="org1",
        kind="time",
        target="30",
        deadline=now - 10,
        wake_prompt="Wake up",
    )
    w_future = SessionWait(
        id="wait_future",
        session_id="s1",
        tenant_org_id="org1",
        kind="time",
        target="60",
        deadline=now + 100,
        wake_prompt="Not yet",
    )

    await store.create_wait(w_due)
    await store.create_wait(w_future)

    claimed = await claim_due_waits(None, store, now=now)
    assert len(claimed) == 1
    assert claimed[0].id == "wait_due"
    assert claimed[0].status == "claimed"

    # Second claim returns nothing (already claimed)
    claimed2 = await claim_due_waits(None, store, now=now)
    assert len(claimed2) == 0

    # Resolving wait sets status completed
    res = await store.resolve_wait("s1", "wait_due", "org1", "completed")
    assert res is not None
    assert res.status == "completed"


def test_process_id_validation() -> None:
    """H2: Validate process identifiers adhere to p<6-hex-digits>."""
    assert is_valid_id("p123456")
    assert is_valid_id("pabcdef")
    assert not is_valid_id("123456")
    assert not is_valid_id("p12345")  # too short
    assert not is_valid_id("p1234567")  # too long
    assert not is_valid_id("p12345g")  # invalid hex
    assert not is_valid_id("; rm -rf /")  # injection attempt


@pytest.mark.asyncio
async def test_rewind_locked_session_refused() -> None:
    """H3: Rewind is refused with 409 if a turn is currently locked/live."""
    request = MagicMock()
    session = SessionRecord(
        session_id="s_locked",
        tenant_org_id="org1",
        tenant_user_id="u1",
        title="Session",
        source="web",
        sandbox_status=SandboxStatus.RUNNING,
        conversation_history=[],
    )

    store = AsyncMock()
    store.get_session = AsyncMock(return_value=session)
    request.app.state.session_store = store

    # Simulate locked turn
    lock = MagicMock()
    lock.locked.return_value = True
    locks = MagicMock()
    locks.lock.return_value = lock
    request.app.state.session_write_locks = locks

    request.state.context = RequestContext(
        user_id="u1", org_id="org1", email="u1@example.com", roles=["admin"]
    )

    with pytest.raises(HTTPException) as exc:
        await rewind_session("s_locked", RewindSessionRequest(target_turn=1), request)
    assert exc.value.status_code == 409


@pytest.mark.asyncio
async def test_goal_ceilings_and_wall_time_enforcement() -> None:
    """H4: Goal ceilings enforce max_wall_time_seconds and flag non-ACTIVE goals as exceeded."""
    store = InMemoryGoalStore()
    now = int(time.time())

    # Wall time limit exceeded
    goal = SessionGoal(
        id="g1",
        session_id="s_goal",
        tenant_org_id="org1",
        description="Test Goal",
        status=GoalStatus.ACTIVE,
        max_continuations=10,
        max_wall_time_seconds=60,
        created_at=now - 120,  # 2 minutes ago
    )
    await store.create_goal(goal)

    updated_goal, exceeded, warning = await store.record_consumption(
        "s_goal", "org1", tokens=100, cost_usd=0.01
    )
    assert exceeded is True
    assert "Wall time limit exceeded" in str(warning)
    assert updated_goal.status == GoalStatus.FAILED

    # Subsequent record_consumption on FAILED goal must return exceeded=True
    _, exceeded2, warning2 = await store.record_consumption(
        "s_goal", "org1", tokens=10, cost_usd=0.001
    )
    assert exceeded2 is True
    assert "Goal is not active" in str(warning2)


@pytest.mark.asyncio
async def test_artifact_atomic_update_and_content_cap() -> None:
    """H5: Artifact store enforces content caps, deletes artifacts, and increments version."""
    store = InMemoryArtifactStore()

    # Content cap
    huge_content = "x" * (MAX_ARTIFACT_CONTENT_CHARS + 5000)
    art = SessionArtifact(
        id="art_cap",
        session_id="s_art",
        tenant_org_id="org1",
        title="Huge Artifact",
        filename="huge.txt",
        artifact_type="text",
        content=huge_content,
    )
    created = await store.create_artifact(art)
    assert len(created.content) <= MAX_ARTIFACT_CONTENT_CHARS

    # Atomic update increments version
    updated = await store.update_artifact("s_art", "art_cap", "org1", "Updated content")
    assert updated is not None
    assert updated.version == 2
    assert updated.content == "Updated content"

    # Delete artifacts
    await store.delete_artifacts("s_art", "org1")
    assert await store.get_artifact("s_art", "art_cap", "org1") is None


@pytest.mark.asyncio
async def test_fork_metadata_sanitization() -> None:
    """H6: Fork cleanses sensitive and session-bound metadata keys."""
    request = MagicMock()
    parent = SessionRecord(
        session_id="s_parent",
        tenant_org_id="org1",
        tenant_user_id="u1",
        title="Parent Session",
        source="web",
        sandbox_status=SandboxStatus.RUNNING,
        conversation_history=[],
        metadata={
            "public_link": "https://example.com/share/secret",
            "slack_channel_id": "C12345",
            "slack_thread_ts": "123.456",
            "sandbox_id": "sbx_old",
            "plan_md": "# Architecture Plan",
        },
    )

    created_sessions: list[SessionRecord] = []
    store = AsyncMock()
    store.get_session = AsyncMock(return_value=parent)
    store.create_session = AsyncMock(side_effect=lambda r: created_sessions.append(r))
    request.app.state.session_store = store
    request.app.state.sandbox_driver = None
    request.app.state.db_manager = None
    request.app.state.transcript_store = None
    request.app.state.event_bus = None

    request.state.context = RequestContext(
        user_id="u1", org_id="org1", email="u1@example.com", roles=["admin"]
    )

    await fork_session("s_parent", ForkSessionRequest(up_to_turn=1), request)

    assert len(created_sessions) == 1
    child = created_sessions[0]
    # Sensitive keys excluded
    assert "public_link" not in child.metadata
    assert "slack_channel_id" not in child.metadata
    assert "sandbox_id" not in child.metadata
    # Safe domain metadata retained
    assert child.metadata.get("plan_md") == "# Architecture Plan"
    assert child.metadata["forked_from"] == {"session_id": "s_parent", "turn": 1}


@pytest.mark.asyncio
async def test_diagnostics_probe_hardening() -> None:
    """H7: Diagnostics probe quotes file paths and resolves local binaries safely."""
    # Command builder quotes paths
    cmd_info = _build_diagnostic_command(".py", "bad file'name.py", "/workspace/dir with spaces")
    assert cmd_info is not None
    binary, command = cmd_info
    assert binary == "ruff"
    assert shlex.quote("bad file'name.py") in command

    # Resolver checks without error
    driver = FakeSandboxDriver()
    res = await _resolve_binary(driver, "sess_h7", "ruff", "/workspace")
    # Fake driver returns empty/fail for command check, so returns None safely without exception
    assert res is None or res == "ruff"

    # Execution returns None cleanly when no binary is found
    diag = await run_diagnostics_on_file(driver, "sess_h7", "test.py")
    assert diag is None


@pytest.mark.parametrize("source", [SessionSource.CHAT, SessionSource.SLACK])
async def test_a_fork_of_a_thread_answers_in_no_thread(source: SessionSource) -> None:
    """Forked to explore in the browser: nothing the fork does is posted where others read."""
    org = f"org_fork_{source.value}"
    store, bus = InMemorySessionStore(), AsyncIOEventBus()
    binding = {
        "chat_platform": "mattermost",
        "chat_conversation_id": "c1",
        "chat_thread_id": "t1",
        "chat_address": "a",
        "chat_requester": "u1",
        "slack_channel_id": "C1",
        "slack_thread_ts": "1.0",
        "slack_bot_id": "",
        "link_access": True,
        "toolsets": ["slack", "slack_read"],
        "mission_id": "m1",
        "mission_run_id": "r1",
        "harness_threads": {"claude_code:runner": {"id": "th", "seen": 1}},
        "a_binding_added_later": "x",
    }
    await store.create_session(
        SessionRecord(
            session_id=f"parent_{source.value}",
            tenant_org_id=org,
            tenant_user_id="u1",
            title="thread",
            source=source,
            metadata={**binding, "plan_md": "# Plan", "agent_id": "reviewer"},
        )
    )
    request = MagicMock()
    request.app.state.session_store = store
    request.app.state.sandbox_driver = None
    request.app.state.db_manager = None
    request.app.state.transcript_store = None
    request.app.state.event_bus = bus
    request.state.context = RequestContext(
        user_id="u1", org_id=org, email="u1@example.com", roles=["admin"]
    )

    forked = await fork_session(f"parent_{source.value}", ForkSessionRequest(), request)

    child = await store.get_session(forked.session_id)
    assert child is not None and child.source == SessionSource.WEB_UI
    assert set(child.metadata) & set(binding) == set()
    assert child.metadata["plan_md"] == "# Plan" and child.metadata["agent_id"] == "reviewer"

    # Forks made before the list above existed kept the thread they came from.
    older = SessionRecord(
        session_id=f"older_{source.value}",
        tenant_org_id=org,
        tenant_user_id="u1",
        title="thread (fork)",
        source=source,
        metadata={**binding, "forked_from": child.metadata["forked_from"]},
    )
    await store.create_session(older)

    bridge = MagicMock(follow=AsyncMock())
    core = MagicMock(session_store=store, event_bus=bus, cluster_dsn=None)
    bridges = MagicMock(org_id=org, mattermost=bridge)
    listener = asyncio.create_task(_follow_sessions(core, bridges))
    await asyncio.sleep(0.05)
    for session_id in (forked.session_id, older.session_id, f"parent_{source.value}"):
        await publish_session_update(bus, session_id, org, {"is_processing": True})
    await asyncio.sleep(0.1)
    listener.cancel()
    shown = [call.args[0] for call in bridge.follow.await_args_list]
    assert shown == [f"parent_{source.value}"]
