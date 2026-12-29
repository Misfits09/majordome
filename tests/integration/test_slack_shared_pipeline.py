"""Slack runs on the same turn pipeline as the web cockpit.

These use the real orchestrator, turn handler, event bus and session store; only the model
is scripted. They prove a Slack thread is a first-class session (persisted, persona-bound,
tool-scoped), and that questions/approvals can be answered only by the person who asked.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from agent_core.orchestrator import AsyncReActOrchestrator
from agent_core.tools import github_client
from agent_core.tools.registry import ToolRegistry
from api.events import AsyncIOEventBus
from api.services.metrics import build_backpressure
from api.services.settings import save_org_config
from api.services.transcript import InMemoryTranscriptStore
from api.store import InMemorySessionStore
from api.turns import callbacks as turn_callbacks
from api.turns.limits import TURN_LIMITS_KEY, last_limits, strictest
from api.turns.tasks import run_guarded_turn
from slack_assistant.assistant import SlackAssistant
from slack_assistant.config import SlackAssistantSettings
from slack_assistant.policy import SlackOrgPolicy

from specifications.interfaces.agent import PUBLISHING_TOOLS, GithubAccess, TurnOverlay
from specifications.interfaces.llm import (
    ChatMessage,
    LLMGatewayProtocol,
    ModelExecutionError,
    StreamChunk,
)
from specifications.interfaces.session import SessionSource

THREAD = ("C1", "1.0")
SESSION_ID = "slack_C1_1_0"


@dataclass
class ScriptedModel(LLMGatewayProtocol):
    """Replays tool calls then a final answer built from the tool results it saw."""

    script: list[tuple[str, dict[str, Any]]] = field(default_factory=list)
    requests: list[Any] = field(default_factory=list)
    gate: asyncio.Event | None = None
    started: asyncio.Event = field(default_factory=asyncio.Event)
    final_text: str | None = None

    def agent_requests(self) -> list[Any]:
        """Requests of the ReAct loop (they carry tools); auxiliary calls (titles, summaries) do not."""
        return [r for r in self.requests if r.tools]

    async def chat_stream(self, request: Any) -> AsyncIterator[StreamChunk]:
        self.requests.append(request)
        self.started.set()
        if self.gate is not None:
            await self.gate.wait()
        results = [m.content for m in request.messages if m.role == "tool"]
        if len(results) < len(self.script):
            name, arguments = self.script[len(results)]
            yield StreamChunk(
                tool_call_delta={
                    "index": 0,
                    "id": f"call_{len(results)}",
                    "function": {"name": name, "arguments": json.dumps(arguments)},
                }
            )
            return
        yield StreamChunk(
            text_delta=self.final_text or "DONE " + " | ".join(str(r) for r in results)
        )

    async def check_budget(self, tenant_org_id: str, tenant_user_id: str) -> bool:
        return True

    async def record_usage(self, *args: Any, **kwargs: Any) -> None:
        return None


class Stack:
    def __init__(
        self, model: ScriptedModel, policy: SlackOrgPolicy | None = None, app: Any = None
    ) -> None:
        self.model = model
        self.bus = AsyncIOEventBus()
        self.store = InMemorySessionStore()
        self.registry = ToolRegistry()
        self.orchestrator = AsyncReActOrchestrator(
            gateway=model, registry=self.registry, transcript_store=InMemoryTranscriptStore()
        )
        self.gate, self.locks = build_backpressure()
        self.say = AsyncMock()
        org_policy = policy or SlackOrgPolicy()

        async def resolve_policy(_org: str) -> SlackOrgPolicy:
            return org_policy

        async def run_turn(
            *,
            session_id: str,
            prompt: str,
            overlay: TurnOverlay,
            author_user_id: str,
            message_id: str | None = None,
        ) -> None:
            await run_guarded_turn(
                session_id=session_id,
                prompt=prompt,
                message_id=message_id,
                orchestrator=self.orchestrator,
                event_bus=self.bus,
                driver=None,
                registry=self.registry,
                store=self.store,
                author_user_id=author_user_id,
                concurrency_gate=self.gate,
                session_locks=self.locks,
                overlay=overlay,
            )

        self.assistant = SlackAssistant(
            orchestrator=self.orchestrator,
            settings=SlackAssistantSettings(
                slack_user_turns_per_minute=0, slack_channel_turns_per_minute=0
            ),
            session_store=self.store,
            tool_registry=self.registry,
            event_bus=self.bus,
            run_turn_fn=run_turn,
            resolve_slack_policy_fn=resolve_policy,
            app=app,
        )
        self.assistant._resolve_slack_user_name = AsyncMock(return_value="Alice")  # type: ignore[method-assign]

    def send(
        self, text: str = "<@UBOT> go", user: str = "U1", thread_ts: str = THREAD[1], **more: Any
    ) -> Any:
        return asyncio.create_task(
            self.assistant.process_incoming_request(
                channel_id=THREAD[0],
                thread_ts=thread_ts,
                raw_text=text,
                say_fn=self.say,
                user_id=user,
                channel_type="channel",
                team_id="T1",
                **more,
            )
        )

    def posted(self) -> str:
        return " ".join(json.dumps(c.kwargs, default=str) for c in self.say.call_args_list)


def _queue_in(stack: Stack) -> Any:
    """The platform's hold for messages sent while a turn runs (steering), on the stack's stores."""
    from api.services.queued_messages import hold_for_running_turn

    async def hold(
        *, session_id: str, prompt: str, author_user_id: str, message_id: str, overlay: Any
    ) -> str | bool:
        record = await stack.store.get_session(session_id)
        assert record is not None
        held = await hold_for_running_turn(
            session_store=stack.store,
            orchestrator=stack.orchestrator,
            event_bus=stack.bus,
            db_mgr=None,
            org_id=record.tenant_org_id,
            session_id=session_id,
            prompt=prompt,
            delivery="steer",
            message_id=message_id,
            author_user_id=author_user_id,
            overlay=overlay,
        )
        return (held.reason or True) if held is not None else False

    return hold


def _gate_body(value: str, user: str) -> dict[str, Any]:
    return {
        "actions": [{"value": value}],
        "channel": {"id": THREAD[0]},
        "container": {"thread_ts": THREAD[1]},
        "user": {"id": user},
    }


async def _wait_for(predicate: Any, seconds: float = 5.0) -> None:
    async with asyncio.timeout(seconds):
        while not predicate():  # noqa: ASYNC110 - polling a plain predicate in a test
            await asyncio.sleep(0.01)


@pytest.mark.asyncio
async def test_a_slack_thread_is_a_persisted_cockpit_visible_session() -> None:
    stack = Stack(ScriptedModel())
    await stack.send()

    record = await stack.store.get_session(SESSION_ID)
    assert record is not None
    assert record.source == SessionSource.SLACK
    assert record.metadata["toolsets"] == ["slack", "slack_read"]
    # A shared channel thread belongs to the workspace, never to the member who spoke first,
    # so no member's credentials are used in it.
    assert record.tenant_user_id == "slack_global"
    # Readable by the organization from its link, listed only for those who take part.
    assert record.metadata["link_access"] is True and not record.is_shared
    roles = [m.role for m in record.conversation_history]
    assert roles == ["user", "assistant"]
    assert "[Speaker: Alice (<@U1>)]" in (record.conversation_history[0].content or "")
    assert "DONE" in stack.posted()


@pytest.mark.asyncio
async def test_uploaded_files_reach_the_model_as_attachments() -> None:
    from specifications.interfaces.llm import AttachmentRef

    async def ingest(**kwargs: Any) -> AttachmentRef:
        return AttachmentRef(
            name=str(kwargs["name"]),
            mime="text/plain",
            sha256="abc",
            size=11,
            workspace_path="/workspace/.attachments/abc/server.log",
            text="boom: error",
        )

    class Downloader:
        async def download(self, file: Any) -> bytes:
            return b"boom: error"

    model = ScriptedModel()
    stack = Stack(model)
    stack.assistant._ingest_attachment_fn = ingest
    stack.assistant._file_downloader = Downloader()  # type: ignore[assignment]
    await asyncio.wait_for(
        stack.assistant.process_incoming_request(
            channel_id=THREAD[0],
            thread_ts=THREAD[1],
            raw_text="<@UBOT> read this",
            say_fn=stack.say,
            user_id="U1",
            channel_type="channel",
            team_id="T1",
            files=[
                {"id": "F1", "name": "server.log", "mimetype": "text/plain", "url_private": "u"}
            ],
        ),
        5,
    )
    first = model.agent_requests()[0]
    attached = [a for m in first.messages for a in (m.attachments or [])]
    assert [a.name for a in attached] == ["server.log"]


@pytest.mark.asyncio
async def test_the_org_persona_and_tool_scope_apply_to_slack_turns() -> None:
    model = ScriptedModel()
    stack = Stack(
        model,
        SlackOrgPolicy(
            default_agent_persona="persona-security", allowed_tools=("file_read", "web_search")
        ),
    )
    await stack.send()

    request = model.agent_requests()[0]
    system_text = "\n".join(m.content or "" for m in request.messages if m.role == "system")
    assert "You are a security auditor" in system_text  # the bound persona's prompt
    assert "Slack thread" in system_text  # the Slack overlay on top of it
    # persona whitelist (file_read, web_search, web_fetch) intersected with the org's Slack scope
    assert {t.name for t in request.tools} == {"file_read", "web_search"}


@pytest.mark.asyncio
async def test_only_the_requester_may_approve_and_a_stranger_is_refused() -> None:
    model = ScriptedModel(
        script=[
            (
                "request_approval",
                {"action_type": "deploy", "description": "ship it", "risk_level": "high"},
            )
        ]
    )
    stack = Stack(model)
    task = stack.send(user="U1")
    await _wait_for(lambda: "approve_action" in stack.posted())

    action_id = next(iter(stack.assistant._gate_owners))
    reply = AsyncMock()
    await stack.assistant._resolve_approval(
        _gate_body(action_id, "U_STRANGER"), reply, approved=True
    )
    assert "only the person who asked" in reply.call_args.kwargs["text"].lower()
    assert not task.done(), "a stranger's click must not release the turn"

    await stack.assistant._resolve_approval(_gate_body(action_id, "U1"), reply, approved=True)
    await asyncio.wait_for(task, 5)
    assert "Approved by the user" in stack.posted()
    assert action_id not in stack.assistant._gate_owners


def _use_real_callbacks(stack: Stack) -> None:
    """Who people are, and what their clicks do, as the platform wires it; a recorded Web API."""
    from api.bootstrap.slack import _SlackCallbacks

    client = AsyncMock()
    client.chat_postMessage = stack.say
    stack.assistant.app = MagicMock(client=client)
    stack.assistant._slack_api_ready = True
    core: Any = SimpleNamespace(
        session_store=stack.store,
        orchestrator=stack.orchestrator,
        event_bus=stack.bus,
        db_manager=None,
        gateway=stack.model,
    )
    callbacks = _SlackCallbacks(core)
    stack.assistant.resolve_user_fn = callbacks.resolve_user
    stack.assistant.guest_user_fn = callbacks.guest_user
    stack.assistant._slack_user_fn = callbacks.slack_user_of
    stack.assistant._answer_approval_fn = callbacks.answer_approval


async def _member_works_in_the_web_app(
    monkeypatch: pytest.MonkeyPatch, *, linked: bool, gate: tuple[str, dict[str, Any]]
) -> tuple[Stack, asyncio.Task[None]]:
    """A guest (U1) asked in the thread; then a member (U2 in Slack, when linked) carries on from
    the web app, and their turn asks for something. The real Slack callbacks answer it."""
    from api.bootstrap import slack as slack_bootstrap

    async def find_member(_db: Any, slack_user: str, *_: Any) -> tuple[str, str] | None:
        return ("member-ada", "default_org") if linked and slack_user == "U2" else None

    async def slack_user(_db: Any, _org: str, member: str) -> str | None:
        return "U2" if linked and member == "member-ada" else None

    monkeypatch.setattr(slack_bootstrap, "find_member", find_member)
    monkeypatch.setattr(slack_bootstrap, "linked_slack_user", slack_user)
    model = ScriptedModel()
    stack = Stack(model)
    _use_real_callbacks(stack)
    await stack.send(user="U1")
    stack.assistant._start_delivery({"default_org"})
    await asyncio.sleep(0)
    model.script = [gate]
    turn = asyncio.create_task(
        run_guarded_turn(
            session_id=SESSION_ID,
            prompt="carry on",
            orchestrator=stack.orchestrator,
            event_bus=stack.bus,
            driver=None,
            registry=stack.registry,
            store=stack.store,
            author_user_id="member-ada",
            concurrency_gate=stack.gate,
            session_locks=stack.locks,
        )
    )
    return stack, turn


DEPLOY = (
    "request_approval",
    {"action_type": "deploy", "description": "ship it", "risk_level": "high"},
)


@pytest.mark.parametrize("forgotten", [False, True], ids=["same_process", "another_replica"])
async def test_a_web_members_approval_is_theirs_not_the_last_slack_requesters(
    monkeypatch: pytest.MonkeyPatch, forgotten: bool
) -> None:
    stack, turn = await _member_works_in_the_web_app(monkeypatch, linked=True, gate=DEPLOY)
    await _wait_for(lambda: "approve_action" in stack.posted())
    action_id = next(iter(stack.assistant._gate_owners))
    if forgotten:
        stack.assistant._gate_owners.clear()
    reply = AsyncMock()

    await stack.assistant._resolve_approval(_gate_body(action_id, "U1"), reply, approved=True)
    assert "only the person who asked" in reply.call_args.kwargs["text"].lower()
    assert not turn.done(), "the guest who asked before does not approve the member's work"

    await stack.assistant._resolve_approval(_gate_body(action_id, "U2"), reply, approved=True)
    await asyncio.wait_for(turn, 5)
    stack.assistant._stop_delivery()


@pytest.mark.parametrize("forgotten", [False, True], ids=["same_process", "another_replica"])
async def test_a_member_known_by_their_email_answers_and_stops_their_own_work(
    monkeypatch: pytest.MonkeyPatch, forgotten: bool
) -> None:
    """Ada never connected her Slack account: the organization matches her by e-mail address, for
    her clicks as for her messages. What a pull request then starts is hers to stop too."""
    from api.bootstrap import slack as slack_bootstrap

    async def find_member(
        _db: Any, _user: str, org: str, email: str | None = None
    ) -> tuple[str, str] | None:
        return ("member-ada", org) if email == "ada@example.com" else None

    async def profile(user: str) -> dict[str, Any]:
        email = "ada@example.com" if user == "U2" else "eve@example.com"
        return {"team_id": "T1", "is_email_confirmed": True, "profile": {"email": email}}

    monkeypatch.setattr(slack_bootstrap, "find_member", find_member)
    stack = Stack(
        ScriptedModel(script=[("git_push", {"branch": "feat/x"})]),
        SlackOrgPolicy(auto_link_by_verified_email=True),
    )
    stack.assistant.team_id = "T1"
    stack.assistant._fetch_slack_user = profile  # type: ignore[method-assign]
    _use_real_callbacks(stack)
    stack.assistant._stop_session_fn = AsyncMock(return_value=0)

    async def says_stop(user: str) -> None:
        message = {"user": user, "channel": THREAD[0], "thread_ts": THREAD[1], "text": "stop"}
        await stack.assistant._stop_from_message({**message, "team": "T1"}, addressed=True)

    async def stop(user: str) -> str:
        return await stack.assistant._stop_text(
            {"channel_id": THREAD[0], "user_id": user, "team_id": "T1"}
        )

    turn = stack.send(user="U2")
    await _wait_for(lambda: "approve_action" in stack.posted())
    action_id = next(iter(stack.assistant._gate_owners))
    if forgotten:
        stack.assistant._gate_owners.clear()
    reply = AsyncMock()
    await stack.assistant._resolve_approval(_gate_body(action_id, "U1"), reply, approved=True)
    assert "only the person who asked" in reply.call_args.kwargs["text"].lower()
    assert "nothing running" in await stop("U1")
    assert not turn.done()
    await stack.assistant._resolve_approval(_gate_body(action_id, "U2"), reply, approved=True)
    assert "Approved" in str(reply.call_args)
    await asyncio.wait_for(turn, 5)

    stack.assistant._start_delivery({"default_org"})
    await asyncio.sleep(0)
    stack.model.script.append(DEPLOY)  # the push has had its result
    event_turn = asyncio.create_task(
        run_guarded_turn(
            session_id=SESSION_ID,
            prompt="CI finished.",
            orchestrator=stack.orchestrator,
            event_bus=stack.bus,
            driver=None,
            registry=stack.registry,
            store=stack.store,
            concurrency_gate=stack.gate,
            session_locks=stack.locks,
            overlay=TurnOverlay(),
        )
    )
    try:
        await _wait_for(lambda: "in Majordome" in stack.posted())
        await says_stop("U1")
        assert not event_turn.done(), "not hers to stop"
        await says_stop("U2")
        await asyncio.wait_for(event_turn, 5)
    finally:
        stack.assistant._stop_delivery()


@pytest.mark.parametrize(
    "gate", [DEPLOY, ("ask_question", {"question": "Which?", "options": ["a", "b"]})]
)
async def test_what_a_member_unknown_to_slack_is_asked_has_no_buttons(
    monkeypatch: pytest.MonkeyPatch, gate: tuple[str, dict[str, Any]]
) -> None:
    stack, turn = await _member_works_in_the_web_app(monkeypatch, linked=False, gate=gate)
    try:
        await _wait_for(lambda: "in Majordome" in stack.posted())
        assert "action_id" not in stack.posted(), "a notice, nothing to click"
        events, _ = stack.bus.replay_since(SESSION_ID, 0)
        gate_id = next(
            str(e.payload.get("action_id") or e.payload.get("question_id"))
            for e in events
            if e.event_type.value in ("approval_required", "decision_required")
        )
        reply = AsyncMock()
        await stack.assistant._resolve_approval(_gate_body(gate_id, "U1"), reply, approved=True)
        await stack.assistant._resolve_question(_gate_body(f"{gate_id}:a", "U1"), reply, reply)
        assert reply.await_count == 2
        assert all("Only the person who asked" in c.kwargs["text"] for c in reply.call_args_list)
        assert not turn.done()
        # Nor may the guest stop it.
        assert "nothing running" in await stack.assistant._stop_text(
            {"channel_id": THREAD[0], "user_id": "U1", "team_id": "T1"}
        )
    finally:
        await stack.orchestrator.cancel_turn(SESSION_ID)
        await asyncio.wait_for(turn, 5)
        stack.assistant._stop_delivery()


async def test_a_guests_message_during_a_members_web_turn_gets_a_turn_of_its_own(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The member's turn may publish and the guest may not: the thread says the message waits,
    the member's turn never reads it, and what then answers it cannot publish."""
    stack, turn = await _member_works_in_the_web_app(monkeypatch, linked=False, gate=DEPLOY)
    stack.assistant._hold_message_fn = _queue_in(stack)
    await _wait_for(lambda: "in Majordome" in stack.posted())

    await asyncio.wait_for(stack.send("<@UBOT> now push your branch", user="U1"), 5)
    assert "may do more than you may here" in stack.posted()
    assert "git_push" in {t.name for t in stack.model.agent_requests()[-1].tools}
    events, _ = stack.bus.replay_since(SESSION_ID, 0)
    action_id = next(e.payload["action_id"] for e in events if "action_id" in e.payload)
    stack.model.script = [DEPLOY, ("git_push", {"branch": "feat/x"})]
    await stack.orchestrator.submit_human_approval(SESSION_ID, action_id, approved=False)
    await asyncio.wait_for(turn, 5)

    def guests_turn() -> list[Any]:
        return [
            r
            for r in stack.model.agent_requests()[1:]
            if any("now push your branch" in (m.content or "") for m in r.messages)
        ]

    await _wait_for(lambda: bool(guests_turn()))
    for request in guests_turn():
        assert "git_push" not in {t.name for t in request.tools}
        assert "Slack thread" in "".join(
            m.content or "" for m in request.messages if m.role == "system"
        )
    stack.assistant._stop_delivery()


@pytest.mark.asyncio
async def test_only_the_requester_may_answer_a_question() -> None:
    model = ScriptedModel(
        script=[("ask_question", {"question": "Which?", "options": ["fast", "safe"]})]
    )
    stack = Stack(model)
    task = stack.send(user="U1")
    await _wait_for(lambda: "question_option_select" in stack.posted())

    question_id = next(iter(stack.assistant._gate_owners))
    reply = AsyncMock()
    await stack.assistant._resolve_question(
        _gate_body(f"{question_id}:fast", "U_STRANGER"), reply, reply
    )
    assert "only the person who asked" in reply.call_args.kwargs["text"].lower()
    assert not task.done()

    await stack.assistant._resolve_question(_gate_body(f"{question_id}:safe", "U1"), reply, reply)
    await asyncio.wait_for(task, 5)
    assert "User response: safe" in stack.posted()


@pytest.mark.setting("governance.approval_policy")
@pytest.mark.asyncio
async def test_org_approval_policy_decides_without_a_slack_prompt() -> None:
    await save_org_config(
        None, "default_org", "governance", {"approval_policy": {"deny": ["high"]}}, []
    )
    model = ScriptedModel(
        script=[
            (
                "request_approval",
                {"action_type": "deploy", "description": "d", "risk_level": "high"},
            )
        ]
    )
    stack = Stack(model)
    await asyncio.wait_for(stack.send(), 5)

    assert "approve_action" not in stack.posted(), "policy-decided gates are not shown to humans"
    assert "Denied by the user" in stack.posted()


@pytest.mark.asyncio
async def test_messages_in_one_thread_run_one_at_a_time() -> None:
    model = ScriptedModel()
    model.gate = asyncio.Event()
    stack = Stack(model)
    first = stack.send("<@UBOT> first")
    await asyncio.wait_for(model.started.wait(), 5)
    second = stack.send("<@UBOT> second")
    await asyncio.sleep(0.2)
    assert len(model.agent_requests()) == 1, "the second message must wait for the first turn"

    model.gate.set()
    await asyncio.wait_for(asyncio.gather(first, second), 10)
    assert len(model.agent_requests()) == 2
    record = await stack.store.get_session(SESSION_ID)
    assert record is not None
    assert [m.role for m in record.conversation_history].count("user") == 2


@pytest.mark.asyncio
async def test_an_agent_allowed_every_tool_keeps_the_slack_tools() -> None:
    """The default agent's whitelist is ``["*"]``: Slack must not intersect with the wildcard
    itself, which left the model with no tools at all (it then wrote its calls as text)."""
    model = ScriptedModel()
    stack = Stack(model, SlackOrgPolicy(default_agent_persona="persona-general"))
    await stack.send()

    assert model.requests and model.requests[0].tools, "the turn reached the model with tools"
    names = {t.name for t in model.requests[0].tools}
    assert {"web_search", "file_read", "bash_exec"} <= names
    assert not names & {"git_push", "git_open_pr", "git_revert"}, "Slack's blocklist still applies"


async def _tools_for_dm(*, linked: bool, restrict: bool) -> set[str]:
    model = ScriptedModel()
    stack = Stack(
        model,
        SlackOrgPolicy(default_agent_persona="persona-general", restrict_linked_members=restrict),
    )

    async def resolve(slack_user: str, email: str | None, org: str) -> tuple[str, str] | None:
        return ("member-alice", org) if linked else None

    stack.assistant.resolve_user_fn = resolve  # type: ignore[assignment]
    await stack.assistant.process_incoming_request(
        channel_id="D1",
        thread_ts="1.1",
        raw_text="push my branch",
        say_fn=stack.say,
        user_id="U1",
        channel_type="im",
        team_id="T1",
    )
    assert model.requests and model.requests[0].tools
    return {t.name for t in model.requests[0].tools}


@pytest.mark.asyncio
@pytest.mark.setting("slack.restrict_linked_members")
async def test_a_linked_members_own_request_is_not_held_to_the_anonymous_blocklist() -> None:
    """The blocklist is for anyone in the workspace; a linked member's DM runs as them (they
    were refused git_push while the generic GitHub API wrote with their account)."""
    publishing = {"git_push", "git_open_pr"}

    assert publishing <= await _tools_for_dm(linked=True, restrict=False)
    assert not publishing & await _tools_for_dm(linked=True, restrict=True)
    assert not publishing & await _tools_for_dm(linked=False, restrict=False)


OPEN_A_PULL_REQUEST = (
    "github_api",
    {
        "method": "POST",
        "path": "/repos/acme/app/pulls",
        "body": {"title": "t", "head": "x", "base": "main"},
    },
)


def _record_github(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str]]:
    """What reaches GitHub, with the organization's App installed on every repository."""
    sent: list[tuple[str, str]] = []

    async def write_access(*_: Any, **__: Any) -> GithubAccess:
        return GithubAccess("ghs_app")

    def receive(request: httpx.Request) -> httpx.Response:
        sent.append((request.method, request.url.path))
        return httpx.Response(200, json={"number": 1})

    real = httpx.AsyncClient
    monkeypatch.setattr(turn_callbacks, "github_write_access", write_access)
    monkeypatch.setattr(
        github_client.httpx,
        "AsyncClient",
        lambda **kwargs: real(transport=httpx.MockTransport(receive), **kwargs),
    )
    return sent


@pytest.mark.parametrize(
    ("channel", "linked", "restrict", "opens"),
    [
        ("C1", False, False, False),
        ("D1", False, False, False),
        ("C1", True, True, False),
        ("D1", True, True, False),
        ("D1", True, False, True),
    ],
    ids=["guest", "guest's DM", "restricted member", "restricted member's DM", "member's DM"],
)
async def test_who_may_not_publish_opens_no_pull_request_through_the_github_api_either(
    monkeypatch: pytest.MonkeyPatch, channel: str, linked: bool, restrict: bool, opens: bool
) -> None:
    sent = _record_github(monkeypatch)
    model = ScriptedModel(script=[OPEN_A_PULL_REQUEST])
    stack = Stack(model, SlackOrgPolicy(restrict_linked_members=restrict))

    async def resolve(*_: Any) -> tuple[str, str] | None:
        return ("member-alice", "default_org") if linked else None

    stack.assistant.resolve_user_fn = resolve  # type: ignore[assignment]
    await stack.assistant.process_incoming_request(
        channel_id=channel,
        thread_ts="1.0",
        raw_text="open the pull request",
        say_fn=stack.say,
        user_id="U1",
        channel_type="im" if channel == "D1" else "channel",
        team_id="T1",
    )
    assert sent == ([("POST", "/repos/acme/app/pulls")] if opens else [])
    if not opens:
        assert "may only read it" in stack.posted(), "and the agent is told why"


async def test_a_pull_request_through_the_github_api_waits_for_its_member_in_a_shared_thread(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """As one through ``git_open_pr`` does, whatever the tool; reading asks nobody."""
    sent = _record_github(monkeypatch)
    read = ("github_api", {"path": "/repos/acme/app/pulls"})
    stack = Stack(ScriptedModel(script=[read, OPEN_A_PULL_REQUEST]))

    async def resolve(user: str, *_: Any) -> tuple[str, str] | None:
        return ("member-alice", "default_org") if user == "U1" else None

    stack.assistant.resolve_user_fn = resolve  # type: ignore[assignment]
    turn = stack.send("<@UBOT> open the pull request", user="U1")
    await _wait_for(lambda: turn.done() or "approve_action" in stack.posted())
    assert [method for method, _ in sent if method != "GET"] == []
    (action_id,) = stack.assistant._gate_owners
    reply = AsyncMock()
    await stack.assistant._resolve_approval(_gate_body(action_id, "U2"), reply, approved=True)
    assert not turn.done()
    await stack.assistant._resolve_approval(_gate_body(action_id, "U1"), reply, approved=True)
    await asyncio.wait_for(turn, 5)
    assert sent[-1] == ("POST", "/repos/acme/app/pulls")


@pytest.mark.parametrize("blocked", ["", "bash_exec"], ids=["default", "operator's own list"])
@pytest.mark.parametrize("channel", ["C1", "C2", "D1"])
async def test_a_guests_turn_and_the_same_rebuilt_from_its_session_have_the_same_limits(
    monkeypatch: pytest.MonkeyPatch, channel: str, blocked: str
) -> None:
    """Only C1 has rules of its own: an agent, and two tools of which the organization allows
    one. The deployment's blocklist adds to what a guest may not do, and takes nothing away."""
    if blocked:
        monkeypatch.setenv("SLACK_BLOCKED_TOOLS", blocked)
    policy = {
        "allowed_tools": ["file_read", "bash_exec", "git_push"],
        "channel_profiles": {
            "C1": {"allowed_tools": ["file_read", "web_search"], "agent_persona": "persona-c1"}
        },
    }
    org = "org_same_limits"
    await save_org_config(None, org, "slack", policy, [])
    stack = Stack(ScriptedModel(), SlackOrgPolicy.from_settings(policy))
    stack.assistant.settings.slack_default_org_id = org
    if blocked:
        stack.assistant.settings.slack_blocked_tools = blocked
    await stack.assistant.process_incoming_request(
        channel_id=channel,
        thread_ts="1.0",
        raw_text="look",
        say_fn=stack.say,
        user_id="U1",
        channel_type="im" if channel == "D1" else "channel",
        team_id="T1",
    )
    record = await stack.store.get_session(f"slack_{channel}_1_0")
    assert record is not None and record.tenant_org_id == org
    live, rebuilt = last_limits(record), await strictest(None, record)
    assert live is not None and live.overlay is not None and rebuilt is not None

    def limits(overlay: TurnOverlay) -> dict[str, Any]:
        wording = ("stable_suffix", "enabled_toolsets")
        return {k: v for k, v in overlay.stored().items() if k not in wording}

    assert limits(live.overlay) == limits(rebuilt)
    assert rebuilt.forge_writes is False and rebuilt.denied_tools >= PUBLISHING_TOOLS
    assert ("bash_exec" in rebuilt.denied_tools) is bool(blocked)
    assert (rebuilt.allowed_tools == {"file_read"}) is (channel == "C1")


async def test_a_message_whose_rules_cannot_be_read_starts_nothing_and_says_so() -> None:
    stack = Stack(ScriptedModel(), SlackOrgPolicy(allowed_tools=("file_read",)))
    known = stack.assistant._resolve_slack_policy_fn

    async def unreadable(_org: str) -> SlackOrgPolicy:
        raise ConnectionError("settings are down")

    stack.assistant._resolve_slack_policy_fn = unreadable
    ephemeral = AsyncMock()
    await stack.send(ephemeral_fn=ephemeral)
    assert not stack.model.requests and await stack.store.get_session(SESSION_ID) is None
    assert "could not read" in ephemeral.await_args.kwargs["text"]

    # Once they were read, a short outage changes nothing: the same rules go on applying.
    stack.assistant._resolve_slack_policy_fn = known
    await stack.send()
    stack.assistant._resolve_slack_policy_fn = unreadable
    before = len(stack.model.requests)
    await stack.send()
    assert len(stack.model.requests) > before
    record = await stack.store.get_session(SESSION_ID)
    limits = last_limits(record) if record is not None else None
    assert limits is not None and limits.overlay is not None
    assert limits.overlay.allowed_tools == frozenset({"file_read"})


async def _before_the_upgrade(stack: Stack, **metadata: Any) -> None:
    """The thread's session as an earlier release left it, seen by a server that just started."""

    def older(record: Any) -> None:
        record.metadata.pop(TURN_LIMITS_KEY, None)
        record.metadata.update(metadata)

    await stack.store.mutate_session(SESSION_ID, "default_org", older)
    stack.assistant._gate_owners.clear()
    stack.assistant._active_turns.clear()


async def test_a_question_from_before_the_upgrade_is_its_requesters_to_answer() -> None:
    stack = Stack(ScriptedModel())
    _use_real_callbacks(stack)
    await stack.send(user="U1")
    await _before_the_upgrade(stack)
    stack.assistant._answer_stored_question_fn = AsyncMock(return_value="They chose safe: go on.")
    stack.model.script = [("git_push", {"branch": "feat/x"}), OPEN_A_PULL_REQUEST]
    reply = AsyncMock()

    await stack.assistant._resolve_question(_gate_body("q1:safe", "U2"), reply, stack.say)
    assert "only the person who asked" in reply.call_args.kwargs["text"].lower()
    await stack.assistant._resolve_question(
        {**_gate_body("q1:safe", "U1"), "team": {"id": "T1"}}, reply, stack.say
    )
    assert "picking the work back up" in reply.call_args.kwargs["text"]
    await asyncio.gather(*stack.assistant._background)

    # Whoever may answer, the work that follows is a guest's.
    results = [m.content for m in stack.model.agent_requests()[-1].messages if m.role == "tool"]
    assert len(results) == 2 and "may only read it" in str(results[1])
    record = await stack.store.get_session(SESSION_ID)
    limits = last_limits(record) if record is not None else None
    assert limits is not None and limits.overlay is not None
    assert (limits.author, limits.overlay.forge_writes) == ("slack:T1:U1", False)


@pytest.mark.parametrize("since", ["nobody", "a member", "the requester"])
async def test_a_wait_from_before_the_upgrade_is_its_requesters_to_stop(
    monkeypatch: pytest.MonkeyPatch, since: str
) -> None:
    """Unless a member went on from the web app since: the wait is then theirs."""
    from api.bootstrap import slack as slack_bootstrap

    async def find_member(_db: Any, user: str, *_: Any) -> tuple[str, str] | None:
        known = {"U1": "member-uma", "U3": "member-ada"}
        return (known[user], "default_org") if user in known else None

    async def slack_user(_db: Any, _org: str, member: str) -> str | None:
        return {"member-uma": "U1", "member-ada": "U3"}.get(member)

    monkeypatch.setattr(slack_bootstrap, "find_member", find_member)
    monkeypatch.setattr(slack_bootstrap, "linked_slack_user", slack_user)
    stack = Stack(ScriptedModel())
    _use_real_callbacks(stack)
    await stack.send(user="U1")
    writer = {"a member": "member-ada", "the requester": "member-uma"}.get(since)
    if writer is not None:
        await stack.store.mutate_session(
            SESSION_ID,
            "default_org",
            lambda r: r.conversation_history.append(
                ChatMessage(role="user", content="carry on", author_user_id=writer)
            ),
        )
    await _before_the_upgrade(stack)
    stopped = AsyncMock(return_value=1)
    stack.assistant._stop_session_fn = stopped

    async def says_stop(user: str) -> None:
        message = {"user": user, "channel": THREAD[0], "thread_ts": THREAD[1], "text": "stop"}
        await stack.assistant._stop_from_message({**message, "team": "T1"}, addressed=True)

    await says_stop("U2")
    stopped.assert_not_awaited()
    await says_stop("U1")
    assert stopped.await_count == (0 if since == "a member" else 1)


@pytest.mark.asyncio
async def test_an_agent_allowlist_does_not_take_back_a_linked_members_tools() -> None:
    """The Slack bot's agent listed its tools: the blocked ones were also removed from that
    list, so a linked member stayed blocked after the denied list was lifted."""
    from slack_assistant.assistant import _Admitted

    stack = Stack(ScriptedModel())
    agent_tools = ["git_push", "git_open_pr", "file_read"]

    async def scope(*, linked: bool, restrict: bool = False) -> set[str]:
        admitted = _Admitted(
            prompt="push",
            title_text="push",
            failure_scope="T1",
            is_dm=False,
            session_user_id="member-alice" if linked else "guest-U1",
            session_org_id="org",
            majordome_user_id="member-alice" if linked else "guest-U1",
            org_policy=SlackOrgPolicy(restrict_linked_members=restrict),
            private=True,
            linked=linked,
        )
        overlay = await stack.assistant._build_overlay(
            channel_id="C1", thread_ts="1.1", admitted=admitted, attachment_note="", attachments=()
        )
        assert overlay.tool_scope is not None
        return set(overlay.tool_scope(agent_tools) or []) - set(overlay.denied_tools or ())

    assert await scope(linked=True) == set(agent_tools)
    assert await scope(linked=True, restrict=True) == {"file_read"}
    assert await scope(linked=False) == {"file_read"}


@pytest.mark.asyncio
async def test_a_message_sent_while_a_turn_runs_steers_it_and_gets_no_notice() -> None:
    """The running turn takes the message at its next step: one answer, no second turn, and
    nothing posted that the person would have to make sense of."""
    model = ScriptedModel(script=[("no_such_tool", {})])
    model.gate = asyncio.Event()
    stack = Stack(model)

    stack.assistant._hold_message_fn = _queue_in(stack)
    first = stack.send("<@UBOT> first")
    await asyncio.wait_for(model.started.wait(), 5)
    await asyncio.wait_for(stack.send("<@UBOT> second"), 5)

    assert "Queued" not in stack.posted()
    assert len(model.agent_requests()) == 1
    model.gate.set()
    await asyncio.wait_for(first, 10)

    steps = model.agent_requests()
    assert len(steps) == 2, "one turn, two steps: no turn of its own for the second message"
    assert "second" in json.dumps([m.content for m in steps[1].messages])


@pytest.mark.asyncio
async def test_an_edit_of_the_request_being_worked_on_steers_the_turn_instead_of_stopping_it() -> (
    None
):
    model = ScriptedModel(script=[("no_such_tool", {})])
    model.gate = asyncio.Event()
    stack = Stack(model)

    stack.assistant._hold_message_fn = _queue_in(stack)
    first = stack.send("<@UBOT> look at the login bug")
    await asyncio.wait_for(model.started.wait(), 5)
    await asyncio.wait_for(
        stack.assistant.process_incoming_request(
            channel_id=THREAD[0],
            thread_ts=THREAD[1],
            raw_text="<@UBOT> look at the login bug #SR-1",
            say_fn=stack.say,
            user_id="U1",
            channel_type="channel",
            team_id="T1",
            message_ts=THREAD[1],
            edited_from="<@UBOT> look at the login bug",
        ),
        5,
    )
    model.gate.set()
    await asyncio.wait_for(first, 10)

    steps = model.agent_requests()
    assert len(steps) == 2, "the turn kept going: nothing was cancelled or started again"
    notice = json.dumps([m.content for m in steps[1].messages])
    assert "edited the request" in notice and "#SR-1" in notice
    assert "Stopped" not in stack.posted() and "Queued" not in stack.posted()


@pytest.mark.asyncio
async def test_stopping_withdraws_the_queued_messages_and_closes_the_waits() -> None:
    """Stopping means stopping: a message queued behind the turn, or a wait at its deadline,
    would otherwise start the work again right after."""
    from types import SimpleNamespace

    from api.bootstrap.slack import _SlackCallbacks
    from api.services.queued_messages import QueuedMessageStore
    from api.services.waits import InMemoryWaitStore, SessionWait

    model = ScriptedModel()
    model.gate = asyncio.Event()
    stack = Stack(model)
    waits = InMemoryWaitStore()
    callbacks = _SlackCallbacks(
        SimpleNamespace(  # type: ignore[arg-type]
            session_store=stack.store,
            orchestrator=stack.orchestrator,
            event_bus=stack.bus,
            db_manager=None,
        ),
        waits,
    )

    stack.assistant._hold_message_fn = _queue_in(stack)
    stack.assistant._stop_session_fn = callbacks.stop_session
    first = stack.send("<@UBOT> first")
    await asyncio.wait_for(model.started.wait(), 5)
    await asyncio.wait_for(stack.send("<@UBOT> second"), 5)
    org = (await stack.store.get_session(SESSION_ID)).tenant_org_id  # type: ignore[union-attr]
    await waits.create_wait(
        SessionWait(
            id="w1", session_id=SESSION_ID, tenant_org_id=org, kind="time", target="", deadline=0
        )
    )

    stop = {"channel": THREAD[0], "thread_ts": THREAD[1], "ts": "1.9", "user": "U1"}
    assert await stack.assistant._stop_from_message(
        {**stop, "text": "<@UBOT> stop"}, addressed=True
    )
    await asyncio.wait_for(first, 10)
    await asyncio.sleep(0.3)

    assert len(model.agent_requests()) == 1, "the queued message did not run"
    assert await QueuedMessageStore(None).pending(org, SESSION_ID) == []
    assert await waits.list_active_waits(SESSION_ID, org) == []
    assert "Stopped by <@U1>" in stack.posted()


SUPPORT = "C_SUPPORT"


def bind_ready(linked_as: str | None = "bob", private: bool = False) -> tuple[Stack, AsyncMock]:
    """A stack whose assistant can run the bind command: a linked (or unlinked) runner, a channel
    the bot was invited to, and the platform's own binding callback over an in-memory store."""
    from api.bootstrap.slack import _SlackCallbacks
    from api.services.missions import MissionStore

    stack = Stack(ScriptedModel())
    assistant = stack.assistant
    assistant._slack_api_ready = True
    assistant.bot_user_id = "UBOT"
    client = MagicMock()
    client.conversations_info = AsyncMock(
        return_value={
            "channel": {
                "id": SUPPORT,
                "name": "support",
                "is_channel": not private,
                "is_group": private,
                "is_private": private,
                "is_member": True,
            }
        }
    )
    assistant.app = MagicMock()
    assistant.app.client = client
    assistant.resolve_user_fn = AsyncMock(
        return_value=(linked_as, "default_org") if linked_as else None
    )
    stack.missions = MissionStore(None)  # type: ignore[attr-defined]
    core = SimpleNamespace(db_manager=None, usage_ledger=None)
    callbacks = _SlackCallbacks(core, missions=lambda: stack.missions)  # type: ignore[arg-type,attr-defined]
    assistant._bind_mission_fn = AsyncMock(side_effect=callbacks.bind_mission)
    return stack, AsyncMock()


async def bind(stack: Stack, respond: AsyncMock, text: str = "bind", channel: str = SUPPORT) -> str:
    await stack.assistant._majordome_command(
        {"text": text, "channel_id": channel, "user_id": "U1", "team_id": "T1"}, respond
    )
    return str(respond.await_args.kwargs["text"])


async def a_mission_of(stack: Stack, owner: str = "bob") -> str:
    from dataclasses import replace

    from tests.unit.test_missions import _mission

    created = await stack.missions.create(  # type: ignore[attr-defined]
        replace(_mission(user=owner), org_id="default_org", name="Support digest"), {}
    )
    return str(created.id)


@pytest.mark.asyncio
async def test_the_owner_binds_a_private_channel_and_a_second_bind_changes_nothing() -> None:
    stack, respond = bind_ready("bob", private=True)
    mission_id = await a_mission_of(stack)

    answer = await bind(stack, respond, f"bind {mission_id}")

    assert SUPPORT in answer and "Support digest" in answer, "the reply names both"
    assert "private" in answer, "and says its reports stay here"
    assert respond.await_args.kwargs["response_type"] == "ephemeral"
    kept = (await stack.missions.get("default_org", mission_id)).slack_bindings  # type: ignore[attr-defined]
    assert [(b.channel, b.private, b.bound_by) for b in kept] == [(SUPPORT, True, "bob")]

    assert "already bound" in await bind(stack, respond, f"bind {mission_id}")


class _FailingModel(ScriptedModel):
    def __init__(self, error: str) -> None:
        super().__init__()
        self.error = error

    async def chat_stream(self, request: Any) -> AsyncIterator[StreamChunk]:
        self.requests.append(request)
        raise ModelExecutionError(self.error)
        yield


@pytest.mark.parametrize(
    ("error", "paused"),
    [("401 invalid api key", True), ("404 model not found: typo/model", False)],
)
async def test_one_persons_failures_pause_only_them_and_only_when_the_platform_failed(
    error: str, paused: bool
) -> None:
    stack = Stack(_FailingModel(error))
    for number in range(3):
        await stack.send(thread_ts=f"17000009{number}.0")
    told = AsyncMock()

    await stack.send(thread_ts="170000094.0", ephemeral_fn=told)
    assert (told.await_count == 1) is paused

    before = len(stack.model.requests)
    await stack.send(user="U2", thread_ts="170000095.0", ephemeral_fn=told)
    assert len(stack.model.requests) > before, "a colleague is served"
