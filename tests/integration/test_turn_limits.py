"""Whose limits a turn runs under, on whichever way it starts.

A guest's work stays a guest's after a restart, a wake, a pull request event or a held message,
and nobody's words join a running turn that may do more than they may.
"""

from __future__ import annotations

import asyncio
import os
import uuid
from dataclasses import replace
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from agent_core.orchestrator import AsyncReActOrchestrator
from agent_core.tools.registry import ToolRegistry
from api.auth.context import RequestContext
from api.db.session import DatabaseSessionManager, current_tenant_org_id
from api.db.store import PostgresSessionStore
from api.events import AsyncIOEventBus
from api.routers.session_turns import ApprovalRequestModel, submit_approval
from api.services.approval_rules import ApprovalRuleStore, StoredRule
from api.services.github_watches import GithubWatchStore
from api.services.metrics import GlobalConcurrencyGate, SessionWriteLocks
from api.services.queued_messages import QueuedMessageStore, hold_for_running_turn
from api.services.settings import save_org_config
from api.services.turn_resume import ResumableTurn
from api.store import InMemorySessionStore
from api.turns.limits import TURN_LIMITS_KEY, TurnLimits, limits_of
from api.turns.tasks import (
    resume_claimed_turn,
    run_guarded_turn,
    start_queued_turns,
    start_turn_on_session,
)
from fastapi import HTTPException
from sandbox_driver.fake_driver import FakeSandboxDriver
from slack_assistant.admission import GUEST, Requester, turn_limits
from slack_assistant.config import SlackAssistantSettings
from slack_assistant.policy import SlackOrgPolicy

from specifications.interfaces.agent import PUBLISHING_TOOLS, TurnOverlay
from specifications.interfaces.events import EventType
from specifications.interfaces.session import (
    SessionRecord,
    SessionSource,
    turn_author,
    who_may_stop,
)
from tests.turn_harness import ScriptedModel

PUSH = ("call", "git_push", {"branch": "feat/x"})
# What a Slack turn of an unlinked person carries.
SLACK_GUEST = turn_limits(SlackAssistantSettings(), SlackOrgPolicy(), "C1", GUEST)
CHAT_GUEST = TurnOverlay().for_guest()


class _Deployment:
    def __init__(self, source: SessionSource, owner: str, store: Any = None) -> None:
        self.org = f"org_limits_{uuid.uuid4().hex[:8]}"
        self.session_id = f"s_{self.org}"
        self.model = ScriptedModel()
        driver = FakeSandboxDriver()
        registry = ToolRegistry(driver=driver, session_id=self.session_id)
        self.state = SimpleNamespace(
            db_manager=None,
            session_store=store or InMemorySessionStore(),
            event_bus=AsyncIOEventBus(),
            orchestrator=AsyncReActOrchestrator(gateway=self.model, registry=registry),
            sandbox_driver=driver,
            tool_registry=registry,
            git_engine=None,
            attachment_service=None,
            global_concurrency_gate=GlobalConcurrencyGate(4),
            session_write_locks=SessionWriteLocks(16),
        )
        self.app: Any = SimpleNamespace(state=self.state)
        self.record = SessionRecord(
            session_id=self.session_id,
            tenant_org_id=self.org,
            tenant_user_id=owner,
            title="thread",
            source=source,
            metadata={"slack_channel_id": "C1"} if source is SessionSource.SLACK else {},
        )

    async def turn(self, author: str, overlay: TurnOverlay | None, prompt: str = "go") -> None:
        store = self.state.session_store
        if await store.get_session(self.session_id) is None:
            await store.create_session(self.record)
        await run_guarded_turn(
            session_id=self.session_id,
            prompt=prompt,
            orchestrator=self.state.orchestrator,
            event_bus=self.state.event_bus,
            driver=self.state.sandbox_driver,
            registry=self.state.tool_registry,
            store=store,
            author_user_id=author,
            overlay=overlay,
        )

    async def hold(self, author: str, overlay: TurnOverlay | None, text: str) -> Any:
        return await hold_for_running_turn(
            session_store=self.state.session_store,
            orchestrator=self.state.orchestrator,
            event_bus=self.state.event_bus,
            db_mgr=None,
            org_id=self.org,
            session_id=self.session_id,
            prompt=text,
            delivery="steer",
            message_id=None,
            author_user_id=author,
            overlay=overlay,
        )

    def events(self, kind: EventType) -> list[dict[str, Any]]:
        events, _ = self.state.event_bus.replay_since(self.session_id, 0)
        return [e.payload for e in events if e.event_type is kind]

    async def settled(self, finals: int) -> None:
        for _ in range(400):
            statuses = self.events(EventType.STATUS_CHANGED)
            if sum(bool(s.get("final")) for s in statuses) >= finals:
                return
            await asyncio.sleep(0.02)
        raise AssertionError(f"{finals} turns never ended")

    async def asks_or_ends(self, turn: asyncio.Task[None]) -> None:
        async with asyncio.timeout(10):
            while not (turn.done() or self.events(EventType.APPROVAL_REQUIRED)):  # noqa: ASYNC110
                await asyncio.sleep(0.02)

    def pushes(self) -> list[str]:
        """What each ``git_push`` the model tried came back with."""
        return [
            str(e.get("result") or e.get("output") or "")
            for e in self.events(EventType.TOOL_COMPLETED)
            if e.get("name") == "git_push"
        ]


def _refused(results: list[str]) -> bool:
    return bool(results) and all("not permitted" in r or "not available" in r for r in results)


@pytest.mark.parametrize("entry", ["resume", "wait", "event", "missed", "queued", "unrecorded"])
async def test_a_slack_guests_work_cannot_publish_however_it_restarts(
    entry: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    deployment = _Deployment(SessionSource.SLACK, "slack:T1")
    if entry == "missed":  # a reviewer wrote while the guest's turn worked
        missed = iter(
            [[{"repo": "acme/api", "pr_number": 7, "summary": "review", "url": "", "woke": False}]]
        )

        async def claim_missed(*_: Any) -> list[dict[str, Any]]:
            return next(missed, [])

        monkeypatch.setattr(GithubWatchStore, "claim_missed", claim_missed)
        deployment.model.steps = [("text", "Looked at it."), PUSH]
    await deployment.turn("slack:T1:U1", SLACK_GUEST)
    if entry == "unrecorded":  # a session from before limits were stored
        await deployment.state.session_store.mutate_session(
            deployment.session_id,
            deployment.org,
            lambda r: r.metadata.pop(TURN_LIMITS_KEY, None),
        )
    if entry != "missed":
        deployment.model.steps = [PUSH]

    if entry in ("resume", "unrecorded"):
        turn = ResumableTurn(
            trace_id="t", session_id=deployment.session_id, org_id=deployment.org, resume_attempt=0
        )
        await resume_claimed_turn(deployment.app, turn)
    elif entry in ("wait", "event"):
        author = "slack:T1:U1" if entry == "wait" else None
        await start_turn_on_session(
            deployment.app,
            deployment.org,
            deployment.session_id,
            "CI finished.",
            author_user_id=author,
        )
    elif entry == "queued":
        await QueuedMessageStore(None).add(
            deployment.org,
            deployment.session_id,
            "m-held",
            "now push it",
            "queue",
            "slack:T1:U1",
            {"overlay": SLACK_GUEST.stored()},
        )
        await start_queued_turns(deployment.app, deployment.org, deployment.session_id)
    await deployment.settled(2)

    assert _refused(deployment.pushes()), deployment.pushes()
    assert not deployment.events(EventType.APPROVAL_REQUIRED)


def _offered(deployment: _Deployment) -> set[str]:
    """The tools of the requests made since it was last asked."""
    requests, deployment.model.requests = deployment.model.requests, []
    assert requests
    return {tool.name for request in requests for tool in request.tools or ()}


@pytest.mark.parametrize(
    "before", ["guest", "member", "nothing_stored", "settings_unreadable", "no_tool_in_common"]
)
async def test_every_event_on_a_guests_thread_keeps_to_its_channels_tools(
    before: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The channel lets people read files only. Neither the second event, nor one cut off by a
    restart, nor one that follows a member's own work, gets the other tools back."""
    deployment = _Deployment(SessionSource.SLACK, "slack:T1")
    if before != "guest":  # there, what the guest's turn stored says it alone
        slack: dict[str, Any] = {"channel_profiles": {"C1": {"allowed_tools": ["file_read"]}}}
        if before == "no_tool_in_common":
            slack["allowed_tools"] = ["web_search"]
        await save_org_config(None, deployment.org, "slack", slack, [])
    in_channel = replace(SLACK_GUEST, allowed_tools=frozenset({"file_read"}))
    await deployment.turn("slack:T1:U1", in_channel)
    assert "bash_exec" not in _offered(deployment)
    if before == "member":
        await deployment.state.session_store.mutate_session(
            deployment.session_id,
            deployment.org,
            lambda r: r.metadata.update({TURN_LIMITS_KEY: {}}),
        )
        await deployment.turn("member-ada", TurnOverlay(gated_tools=PUBLISHING_TOOLS))
        assert "bash_exec" in _offered(deployment)
    elif before != "guest":
        await deployment.state.session_store.mutate_session(
            deployment.session_id,
            deployment.org,
            lambda r: r.metadata.pop(TURN_LIMITS_KEY, None),
        )
    if before == "settings_unreadable":
        unreadable = AsyncMock(side_effect=ConnectionError("no database"))
        monkeypatch.setattr("api.services.slack_limits.resolve_settings", unreadable)

    ended = len([s for s in deployment.events(EventType.STATUS_CHANGED) if s.get("final")])
    for turn in range(1, 4):
        if turn < 3:
            await start_turn_on_session(
                deployment.app, deployment.org, deployment.session_id, "CI finished."
            )
        else:
            interrupted = ResumableTurn(
                trace_id="t",
                session_id=deployment.session_id,
                org_id=deployment.org,
                resume_attempt=0,
            )
            await resume_claimed_turn(deployment.app, interrupted)
        await deployment.settled(ended + turn)
        offered = _offered(deployment)
        assert not {"bash_exec", "git_push"} & offered, turn
        assert ("file_read" in offered) == (
            before not in ("settings_unreadable", "no_tool_in_common")
        ), turn


async def test_a_wake_cut_off_by_a_restart_stays_the_guests() -> None:
    """The platform's own prompt is in no message: the last one written is a member's, whose
    rights the guest's work must not resume under."""
    deployment = _Deployment(SessionSource.SLACK, "slack:T1")
    await deployment.turn("slack:T1:U1", SLACK_GUEST)
    await deployment.turn("member-ada", None, "tidy up")
    await start_turn_on_session(
        deployment.app,
        deployment.org,
        deployment.session_id,
        "CI finished.",
        synthetic_prompt=True,
        author_user_id="slack:T1:U1",
    )
    await deployment.settled(3)
    deployment.model.steps = [PUSH]

    turn = ResumableTurn(
        trace_id="t", session_id=deployment.session_id, org_id=deployment.org, resume_attempt=0
    )
    await resume_claimed_turn(deployment.app, turn)
    await deployment.settled(4)

    assert _refused(deployment.pushes()), deployment.pushes()


async def test_only_the_person_published_for_approves_it() -> None:
    """Ada's turn in a shared thread publishes as her: Bo, who may write there, cannot say yes
    for her, from the web app either."""
    deployment = _Deployment(SessionSource.SLACK, "slack:T1")
    deployment.record.collaborators = ["member-ada", "member-bo"]
    deploy = {"action_type": "deploy", "description": "ship it", "risk_level": "high"}
    deployment.model.steps = [("call", "request_approval", deploy), PUSH]
    ada = TurnOverlay(gated_tools=PUBLISHING_TOOLS, publish_as_user_id="member-ada")
    turn = asyncio.create_task(deployment.turn("member-ada", ada))
    await deployment.asks_or_ends(turn)

    async def approve(member: str) -> Any:
        request = MagicMock()
        request.app.state = deployment.state
        request.state.context = RequestContext(
            user_id=member, org_id=deployment.org, email=f"{member}@example.com", roles=["member"]
        )
        return await submit_approval(
            deployment.session_id, asked["action_id"], ApprovalRequestModel(approved=True), request
        )

    # A deployment publishes nothing in her name: anyone who may write here can allow it.
    (asked,) = deployment.events(EventType.APPROVAL_REQUIRED)
    assert "approver_user_id" not in asked
    await approve("member-bo")
    async with asyncio.timeout(10):
        while len(deployment.events(EventType.APPROVAL_REQUIRED)) < 2:  # noqa: ASYNC110
            await asyncio.sleep(0.02)
    asked = deployment.events(EventType.APPROVAL_REQUIRED)[-1]
    assert asked["approver_user_id"] == "member-ada"
    with pytest.raises(HTTPException) as refused:
        await approve("member-bo")
    assert refused.value.status_code == 403
    assert not turn.done()
    await approve("member-ada")
    await asyncio.wait_for(turn, 5)


@pytest.mark.skipif(not os.getenv("TEST_DATABASE_URL"), reason="needs PostgreSQL")
async def test_the_database_keeps_whose_turn_it_was_and_what_it_wrote_on_its_session() -> None:
    """In memory a turn and its successor share one record; here the next one reads what was saved.
    Ada's work in a workspace's thread wakes as hers: she is asked, neither refused nor obeyed."""
    db = DatabaseSessionManager(os.environ["TEST_DATABASE_URL"])
    deployment = _Deployment(SessionSource.SLACK, "slack:T1", PostgresSessionStore(db))
    current_tenant_org_id.set(deployment.org)
    tasks = [{"id": "1", "title": "Push it", "status": "in_progress"}]
    deployment.model.steps = [("call", "update_task_checklist", {"tasks": tasks})]
    limits = turn_limits(
        SlackAssistantSettings(), SlackOrgPolicy(), "C1", Requester(publishes_as="member-ada")
    )
    await deployment.turn("member-ada", limits)

    record = await deployment.state.session_store.get_session(deployment.session_id)
    assert turn_author(record) == "member-ada" and who_may_stop(record) == ("member-ada",)
    assert limits_of(record, "member-ada") == TurnLimits("member-ada", limits)
    assert [task["title"] for task in record.checklist] == ["Push it"]
    assert record.metadata["active_context"]["tokens"] > 0

    deployment.model.steps.append(PUSH)
    await start_turn_on_session(
        deployment.app,
        deployment.org,
        deployment.session_id,
        "CI finished.",
        author_user_id="member-ada",
    )
    async with asyncio.timeout(10):
        while not deployment.events(EventType.APPROVAL_REQUIRED):  # noqa: ASYNC110
            await asyncio.sleep(0.02)
    (asked,) = deployment.events(EventType.APPROVAL_REQUIRED)
    assert asked["approver_user_id"] == "member-ada"
    await deployment.state.orchestrator.submit_human_approval(
        session_id=deployment.session_id, action_id=asked["action_id"], approved=False
    )
    await deployment.settled(2)
    await db.close()


@pytest.mark.parametrize("asker", ["member-ada", "member-bo"])
async def test_a_remembered_yes_answers_only_for_who_gave_it(asker: str) -> None:
    deployment = _Deployment(SessionSource.WEB_UI, "member-ada")
    deployment.record.collaborators = ["member-bo"]
    deployment.record.metadata["permission_mode"] = "ask"
    await ApprovalRuleStore(None).add(
        StoredRule(
            id=f"apr_{deployment.org}",
            org_id=deployment.org,
            user_id="member-ada",
            scope="session",
            tool="bash_exec",
            command="",
            repository="",
            session_id=deployment.session_id,
            created_at=1,
        )
    )
    deployment.model.steps = [("call", "bash_exec", {"command": "make deploy"})]
    turn = asyncio.create_task(deployment.turn(asker, None))
    await deployment.asks_or_ends(turn)

    assert bool(deployment.events(EventType.APPROVAL_REQUIRED)) == (asker == "member-bo")
    await deployment.state.orchestrator.cancel_turn(deployment.session_id)
    await asyncio.wait_for(turn, 5)


class _SpeaksMidTurn(ScriptedModel):
    """Has someone write in the thread while its first step runs."""

    say: Any = None

    async def chat_stream(self, request: Any) -> Any:
        if self.say is not None:
            say, self.say = self.say, None
            await say()
        async for chunk in super().chat_stream(request):
            yield chunk


@pytest.mark.parametrize("taken", ["while_running", "after_a_restart"])
async def test_a_guests_message_never_joins_a_members_turn(taken: str) -> None:
    """The member's web turn may publish; what a guest writes meanwhile runs as a guest's."""
    deployment = _Deployment(SessionSource.SLACK, "slack:T1")
    model = _SpeaksMidTurn(final_text="Done.")
    deployment.state.orchestrator = AsyncReActOrchestrator(
        gateway=model, registry=deployment.state.tool_registry
    )
    held: list[Any] = []
    words = "now push your branch"

    async def say() -> None:
        held.append(await deployment.hold("slack:U9", CHAT_GUEST, words))

    if taken == "while_running":
        model.say = say
        await deployment.turn("member-ada", None, "tidy up")
    else:
        await deployment.turn("member-ada", None, "tidy up")
        await QueuedMessageStore(None).add(
            deployment.org,
            deployment.session_id,
            "m-guest",
            words,
            "steer",
            "slack:U9",
            {"overlay": CHAT_GUEST.stored()},
        )
        turn = ResumableTurn(
            trace_id="t", session_id=deployment.session_id, org_id=deployment.org, resume_attempt=0
        )
        await resume_claimed_turn(deployment.app, turn)
    # The member's turn has ended (and the one that resumes it); the guest's own follows.
    await deployment.settled(2 if taken == "while_running" else 3)

    if held:
        assert held[0].delivery == "queue" and held[0].reason
        (pending,) = deployment.events(EventType.MESSAGE_PENDING)
        assert pending["reason"] == held[0].reason
    with_words = [  # the agent's own requests; the suggestion written after a turn has no tools
        r for r in model.requests if r.tools and any(words in (m.content or "") for m in r.messages)
    ]
    assert with_words, "the guest's message is answered"
    for request in with_words:
        told = " ".join(m.content or "" for m in request.messages if m.role == "system")
        assert "not available to this person" in told, "it only reached a turn under its limits"


async def test_a_members_message_still_steers_a_colleagues_turn() -> None:
    deployment = _Deployment(SessionSource.WEB_UI, "member-ada")
    model = _SpeaksMidTurn(final_text="Done.")
    deployment.state.orchestrator = AsyncReActOrchestrator(
        gateway=model, registry=deployment.state.tool_registry
    )
    held: list[Any] = []

    async def say() -> None:
        held.append(await deployment.hold("member-bo", None, "and the docs"))

    model.say = say
    await deployment.turn("member-ada", None)

    assert (held[0].delivery, held[0].reason) == ("steer", None)
