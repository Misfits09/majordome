"""The bot's connection moves from one server to another: every post is made, once.

Real turns, on one session store (in memory and PostgreSQL), shown by two assistants in one
fake Slack that keeps what was posted.
"""

from __future__ import annotations

import asyncio
import os
from collections.abc import AsyncIterator, Callable
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from api.db.session import current_tenant_org_id
from api.turns.tasks import run_guarded_turn
from slack_assistant import delivery, handover
from slack_assistant.assistant import SlackAssistant
from slack_assistant.bot import SlackBot
from slack_assistant.config import SlackAssistantSettings
from slack_assistant.policy import SlackOrgPolicy

from specifications.interfaces.agent import TurnOverlay
from specifications.interfaces.llm import StreamChunk
from specifications.interfaces.session import SessionArtifact, SessionSource
from specifications.interfaces.turn_marks import latest_turn, mark_turn_begun, open_gates
from tests.support.replicas import Deployment, Model, Replica, eventually

QUESTION = ("call", "ask_question", {"question": "Which one?", "options": ["fast", "safe"]})


class PausedModel(Model):
    """Its next answers wait for ``go`` to be set."""

    def __init__(self) -> None:
        super().__init__()
        self.go = asyncio.Event()
        self.go.set()
        self.asked = asyncio.Event()

    async def chat_stream(self, request: Any) -> AsyncIterator[Any]:
        if not request.tools:  # a title, a suggestion: no step of the script
            yield StreamChunk(text_delta="A title", is_finished=True)
            return
        self.asked.set()
        await self.go.wait()
        async for chunk in super().chat_stream(request):
            yield chunk


class SlackSide:
    """What Slack keeps of the thread, whoever posts; ``before`` and ``after`` can cut a post."""

    def __init__(self) -> None:
        self.posts: list[dict[str, Any]] = []
        self.before: Callable[[], Any] | None = None
        self.after: Callable[[], Any] | None = None

    async def post(self, **message: Any) -> dict[str, Any]:
        if self.before is not None:
            await self.before()
        self.posts.append({**message, "ts": f"2.{len(self.posts)}"})
        if self.after is not None:
            await self.after()
        return {"ts": self.posts[-1]["ts"], "channel": "C1"}

    async def replies(self, **_: Any) -> dict[str, Any]:
        return {"messages": [{"user": "UBOT", **p} for p in self.posts]}

    def said(self, words: str) -> int:
        return sum(words in str(p) for p in self.posts)

    def client(self) -> MagicMock:
        client = MagicMock()
        client.chat_postMessage = self.post
        client.conversations_replies = self.replies
        client.conversations_info = AsyncMock(
            return_value={"channel": {"id": "C1", "is_channel": True, "is_member": True}}
        )
        client.users_info = AsyncMock(return_value={"user": {"id": "U1", "team_id": "T1"}})
        client.agents_sessions_setStatus = AsyncMock()
        client.chat_postEphemeral = AsyncMock()
        client.chat_getPermalink = AsyncMock(return_value={"permalink": ""})
        client.files_upload_v2 = AsyncMock()
        return client


def _channel(deployment: Deployment) -> str:
    """One per test: a session's id is its channel's, and the database keeps them."""
    return f"C{deployment.org[-8:]}"


class Server(Replica):
    """One server: its turns, and its assistant for the bot."""

    def __init__(self, deployment: Deployment, slack: SlackSide, name: str) -> None:
        super().__init__(deployment, name)
        d = deployment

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
                event_bus=d.bus,
                driver=d.driver,
                registry=self.state.tool_registry,
                store=d.store,
                db_mgr=d.db,
                author_user_id=author_user_id,
                concurrency_gate=self.gate,
                session_locks=self.locks,
                overlay=overlay,
            )

        user = f"user_{d.org}"
        self.assistant = SlackAssistant(
            orchestrator=self.orchestrator,
            settings=SlackAssistantSettings(
                slack_user_turns_per_minute=0, slack_channel_turns_per_minute=0
            ),
            session_store=d.store,
            tool_registry=self.state.tool_registry,
            event_bus=d.bus,
            run_turn_fn=run_turn,
            bot=SlackBot(id="bot-1", org_id=d.org, name="Bot", bot_token="", app_token=""),
            bind_tenant_fn=current_tenant_org_id.set,
            guest_user_fn=AsyncMock(return_value=user),
            slack_user_fn=AsyncMock(return_value="U1"),
            resolve_slack_policy_fn=AsyncMock(
                return_value=SlackOrgPolicy(live_progress=False, long_output_to_file=False)
            ),
        )
        self.assistant.app = MagicMock(client=slack.client())
        self.assistant._slack_api_ready = True
        self.assistant.team_id = "T1"

    def leads(self) -> None:
        self.assistant._start_delivery({self.deployment.org})

    async def retires(self) -> None:
        await self.assistant.stop_socket_mode()

    async def is_killed(self) -> None:
        """No more of its code runs."""
        await self.retires()
        for task in list(self.assistant._background):
            task.cancel()
        await asyncio.gather(*self.assistant._background, return_exceptions=True)

    def asked(
        self, text: str = "<@UBOT> go", ts: str = "1.0", channel_type: str = "channel"
    ) -> asyncio.Task[None]:
        async def ask() -> None:
            await self.assistant.process_incoming_request(
                channel_id=_channel(self.deployment),
                thread_ts="1.0",
                raw_text=text,
                say_fn=self.assistant.app.client.chat_postMessage,
                user_id="U1",
                channel_type=channel_type,
                team_id="T1",
                message_ts=ts,
            )

        return asyncio.create_task(ask())


class World:
    def __init__(self, deployment: Deployment) -> None:
        self.deployment, self.slack = deployment, SlackSide()
        assert isinstance(deployment.model, PausedModel)
        self.model = deployment.model
        self.old = Server(deployment, self.slack, "old")
        self.new = Server(deployment, self.slack, "new")
        deployment.session_id = self.old.assistant.get_session_id(_channel(deployment), "1.0")

    async def settled(self) -> None:
        """Whatever could still post had the time to."""
        await asyncio.sleep(0.3)


@pytest.fixture(params=["memory", "postgres"])
async def world(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[World]:
    postgres = request.param == "postgres"
    if postgres and not (os.getenv("TEST_DATABASE_URL") and os.getenv("ADMIN_DATABASE_URL")):
        pytest.skip("needs PostgreSQL and the schema-owner connection")
    monkeypatch.setattr(delivery, "FINAL_GRACE_SECONDS", 0.2)
    deployment = Deployment(postgres=postgres, model=PausedModel())
    await deployment.open()
    made = World(deployment)
    with deployment.tenant():
        yield made
    await made.old.is_killed()
    await made.new.is_killed()
    await deployment.close()


async def test_a_turn_under_way_when_the_leader_changes_is_answered_once(world: World) -> None:
    world.model.steps = [("say", "The build is fixed.")]
    world.model.go.clear()
    world.old.leads()
    request = world.old.asked()
    await asyncio.wait_for(world.model.asked.wait(), 10)

    await world.old.retires()
    world.new.leads()
    await world.settled()
    world.model.go.set()
    await asyncio.wait_for(request, 10)
    await world.settled()

    assert world.slack.said("The build is fixed.") == 1
    assert world.slack.said("Done.") == 0


@pytest.mark.parametrize("shown_before", [True, False])
async def test_a_question_is_shown_once_across_the_change(world: World, shown_before: bool) -> None:
    world.model.steps = [QUESTION, ("say", "Went the safe way.")]
    if shown_before:
        world.old.leads()
        request = world.old.asked()
        await eventually(lambda: world.slack.said("Which one?"))
        await world.old.retires()
    else:
        # It asks while nobody holds the connection.
        world.model.go.clear()
        world.old.leads()
        request = world.old.asked()
        await asyncio.wait_for(world.model.asked.wait(), 10)
        await world.old.retires()
        world.model.go.set()
        await eventually(lambda: _asks(world))
        assert world.slack.said("Which one?") == 0

    world.new.leads()
    await eventually(lambda: world.slack.said("Which one?"))
    await world.settled()
    assert world.slack.said("Which one?") == 1

    (gate_id,) = open_gates(await world.deployment.session())
    await world.old.orchestrator.submit_question_answer(
        world.deployment.session_id, gate_id, ["safe"]
    )
    await asyncio.wait_for(request, 10)
    await world.settled()
    assert world.slack.said("Went the safe way.") == 1


async def _asks(world: World) -> bool:
    return bool(open_gates(await world.deployment.session()))


async def _killed_while_posting(world: World, *, reached_slack: bool) -> None:
    async def cut() -> None:
        cutting.set()
        await asyncio.Event().wait()

    cutting = asyncio.Event()
    if reached_slack:
        world.slack.after = cut
    else:
        world.slack.before = cut
    world.model.steps = [("say", "All green.")]
    world.old.leads()
    request = world.old.asked()
    await asyncio.wait_for(cutting.wait(), 10)
    await eventually(lambda: _idle(world))
    request.cancel()
    await world.old.is_killed()
    world.slack.before = world.slack.after = None


async def _idle(world: World) -> bool:
    return not (await world.deployment.session()).is_processing


@pytest.mark.parametrize("reached_slack", [True, False])
async def test_a_server_killed_in_the_middle_of_a_post_neither_loses_nor_repeats_it(
    world: World, monkeypatch: pytest.MonkeyPatch, reached_slack: bool
) -> None:
    monkeypatch.setattr(handover, "CLAIM_SECONDS", 0.5)
    await _killed_while_posting(world, reached_slack=reached_slack)

    world.new.leads()
    await eventually(lambda: world.slack.said("All green."))
    await asyncio.sleep(2)
    assert world.slack.said("All green.") == 1

    # The next one finds nothing to say.
    await world.new.retires()
    world.new.leads()
    await world.settled()
    assert world.slack.said("All green.") == 1


async def test_a_result_and_a_document_nobody_posted_are_posted_by_the_next_leader(
    world: World,
) -> None:
    world.model.steps = [("say", "First answer."), ("say", "Second answer.")]
    world.old.leads()
    await asyncio.wait_for(world.old.asked(), 10)
    await world.old.retires()
    # A turn nobody asked from Slack, while nobody is connected.
    await (await world.old.send("carry on"))
    record = await world.deployment.session()
    document = SessionArtifact(
        id="art-1",
        session_id=record.session_id,
        tenant_org_id=record.tenant_org_id,
        title="Migration plan",
        filename="plan.md",
    )
    world.new.assistant._list_artifacts_fn = AsyncMock(return_value=[document])

    for _ in range(2):
        world.new.leads()
        await eventually(lambda: world.slack.said("Second answer."))
        await world.settled()
        await world.new.retires()

    assert world.slack.said("First answer.") == 1
    assert world.slack.said("Second answer.") == 1
    assert world.slack.said("Migration plan") == 1


async def test_a_message_delivered_again_to_the_next_leader_runs_one_turn(world: World) -> None:
    world.model.steps = [("say", "Once."), ("say", "Twice!")]
    world.old.leads()
    await asyncio.wait_for(world.old.asked(), 10)
    await world.old.retires()
    world.new.leads()
    await asyncio.wait_for(world.new.asked(), 10)
    await world.settled()

    assert len(world.model.work) == 1
    assert world.slack.said("Once.") == 1 and world.slack.said("Twice!") == 0
    # Another message of the thread is no repetition.
    await asyncio.wait_for(world.new.asked(ts="1.5"), 10)
    assert world.slack.said("Twice!") == 1


@pytest.mark.parametrize("where", ["direct message", "channel"])
async def test_each_click_on_retry_runs_the_failed_request_again(world: World, where: str) -> None:
    in_channel = where == "channel"
    world.old.leads()
    world.model.steps = [("break", "")]
    text = "<@UBOT> run the tests" if in_channel else "run the tests"
    kind = "channel" if in_channel else "im"
    await asyncio.wait_for(world.old.asked(text, channel_type=kind), 20)

    def failures() -> int:
        return world.slack.said("retry_request")

    async def click(server: Server, trigger: str) -> None:
        button = {"value": world.deployment.session_id}
        body = {"actions": [button], "user": {"id": "U1"}, "team": {"id": "T1"}}
        await asyncio.wait_for(server.assistant._retry_request({**body, "trigger_id": trigger}), 20)

    await eventually(lambda: failures() == 1)
    await click(world.old, "click-1")
    await eventually(lambda: failures() == 2)
    world.model.steps = [("say", "All green."), ("say", "Twice!")]
    await click(world.old, "click-2")
    await eventually(lambda: world.slack.said("All green.") == 1)

    await world.old.retires()
    world.new.leads()
    await click(world.new, "click-2")
    await world.settled()
    assert world.slack.said("Twice!") == 0, "the same click delivered to the next leader"


async def test_a_turn_cut_off_by_its_servers_stop_is_not_called_done(world: World) -> None:
    async def cut_off(*, session_id: str, message_id: str | None = None, **_: Any) -> None:
        await world.deployment.store.mutate_session(
            session_id,
            world.deployment.org,
            lambda record: mark_turn_begun(record, "turn-1", message_id),
        )

    world.old.assistant._run_turn_fn = cut_off
    world.old.leads()
    await asyncio.wait_for(world.old.asked(), 10)
    assert world.slack.posts == []


async def test_threads_from_before_posts_were_recorded_are_left_alone(world: World) -> None:
    world.model.steps = [("say", "Old news.")]
    world.old.leads()
    await asyncio.wait_for(world.old.asked(), 10)
    await world.old.retires()

    def older(record: Any) -> None:
        metadata = dict(record.metadata)
        metadata.pop(handover.POSTS_KEY)
        record.metadata = metadata

    record = await world.deployment.session()
    assert record.source == SessionSource.SLACK
    ended = latest_turn(record)
    assert ended is not None and ended.ended == "completed"
    await world.deployment.store.mutate_session(record.session_id, record.tenant_org_id, older)

    world.new.leads()
    await world.settled()
    assert world.slack.said("Old news.") == 1


def test_the_record_of_posts_stays_small() -> None:
    record = MagicMock(metadata={})
    for number in range(500):
        handover._write(record, f"answer:{number}", {"at": 1.0, "done": True})
    kept = handover.posts_of(record) or {}
    assert len(kept) == handover.MAX_POSTS_KEPT and "answer:499" in kept
