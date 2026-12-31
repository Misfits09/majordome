"""An approval or a question that waits for a person who left: it reaches them in Slack, once, is
answered there, and closes there when it is answered elsewhere. Real turns, the real courier and
the real Bolt app on PostgreSQL; only Slack's HTTP API is replaced."""

from __future__ import annotations

import asyncio
import json
import os
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any

import pytest
from api.bootstrap.slack import _build_assistant
from api.db.models import InputRequestModel, MembershipModel, OpenPageModel, UserModel
from api.db.session import DatabaseSessionManager
from api.main import app
from api.services import outbound_webhooks
from api.services.input_requests import InputRequestCourier
from api.services.metrics import build_backpressure
from api.services.slack_link import link_member
from api.turns.tasks import start_turn
from slack_assistant.assistant import SlackAssistant
from slack_assistant.bot import SlackBot
from slack_bolt.async_app import AsyncApp
from slack_bolt.authorization import AuthorizeResult
from slack_bolt.request.async_request import AsyncBoltRequest
from slack_sdk.web.async_client import AsyncWebClient
from sqlalchemy import delete, select, update

from specifications.interfaces.events import EventType
from specifications.interfaces.llm import ToolDefinition
from tests.integration.test_rewind import ORG, Platform, platform
from tests.integration.test_slack_bolt_contract import SlackApi
from tests.support.live_tab import live_tab

__all__ = ["platform"]
pytestmark = pytest.mark.skipif(
    not (os.getenv("TEST_DATABASE_URL") and os.getenv("ADMIN_DATABASE_URL")),
    reason="Slack accounts are linked in the database",
)
postgres_only = pytest.mark.parametrize("platform", ["postgres"], indirect=True)


@dataclass
class Away:
    """A member of the organization with a linked Slack account, and the organization's bot."""

    platform: Platform
    owner: DatabaseSessionManager
    slack: SlackApi
    assistant: SlackAssistant
    member: str
    slack_user: str
    replies: list[dict[str, Any]]
    session_id: str = ""

    @property
    def headers(self) -> dict[str, str]:
        return {
            "X-Tenant-Org-Id": ORG,
            "X-Tenant-User-Id": self.member,
            "X-User-Role": "developer",
        }

    async def ask(self, *, question: str = "") -> asyncio.Task[None]:
        """Their turn, which waits for an approval, or an answer to ``question``."""
        registry = app.state.tool_registry

        async def ask_person() -> str:
            if question:
                return str(
                    await registry._turn_callback("question")(question, ["a", "b"], False, None)
                )
            return str(await registry._turn_callback("approval")("deploy", "deploy api", "high"))

        registry.register_dynamic_tool(
            ToolDefinition("ask_person", "Asks.", {"type": "object", "properties": {}}), ask_person
        )
        self.platform.model.steps = [("call", "ask_person", {})]
        self.platform.model.final_text = "Done."
        created = await self.platform.http.post(
            "/v1/sessions", json={"title": "Release <!channel>"}, headers=self.headers
        )
        self.session_id = created.json()["session_id"]
        turn = await start_turn(
            app.state, self.session_id, "go", message_id="m-go", author_user_id=self.member
        )
        assert turn is not None
        for _ in range(200):
            if await self.waiting():
                return turn
            await asyncio.sleep(0.05)
        raise AssertionError("the turn never asked")

    async def waiting(self) -> list[InputRequestModel]:
        async with self.owner.session() as session:
            found = await session.scalars(
                select(InputRequestModel).where(InputRequestModel.session_id == self.session_id)
            )
            return list(found)

    async def minutes_pass(self) -> None:
        async with self.owner.session() as session:
            mine = InputRequestModel.session_id == self.session_id
            for column in (InputRequestModel.opened_at, InputRequestModel.tried_at):
                await session.execute(
                    update(InputRequestModel).where(mine).values({column: column - 200})
                )
            await session.execute(
                update(OpenPageModel)
                .where(OpenPageModel.user_id == self.member)
                .values(seen_at=OpenPageModel.seen_at - 200)
            )

    async def round(self, replicas: int = 1) -> None:
        couriers = [InputRequestCourier(app.state, self.owner) for _ in range(replicas)]
        await asyncio.gather(*(courier.run_once() for courier in couriers))

    def cards(self) -> list[dict[str, Any]]:
        """What was sent to this person, blocks read."""
        sent = [m for m in self.slack.sent("chat.postMessage") if m["channel"] == self.slack_user]
        return [{**m, "blocks": _blocks(m)} for m in sent]

    def closed(self) -> list[str]:
        """What the messages became, none with a button left."""
        updates = self.slack.sent("chat.update")
        assert all('"actions"' not in json.dumps(_blocks(m)) for m in updates)
        return [str(m["text"]) for m in updates]

    async def click(
        self, card: dict[str, Any], label: str, *, by: str = "", thread: str = ""
    ) -> None:
        """A click on the direct message, or on what ``thread`` of the channel shows."""
        blocks = [b for b in card["blocks"] if b["type"] == "actions"]
        block, button = next(
            (b, e) for b in blocks for e in b["elements"] if e["text"]["text"].startswith(label)
        )
        body = {
            "type": "block_actions",
            "team": {"id": "T1"},
            "user": {"id": by or self.slack_user, "team_id": "T1"},
            "channel": {"id": "C1" if thread else f"D{self.slack_user[1:]}"},
            "container": {"type": "message", "message_ts": "90.0", "thread_ts": thread},
            "message": {"ts": "90.0", "blocks": card["blocks"]},
            "response_url": "https://slack.test/respond",
            "trigger_id": uuid.uuid4().hex,
            "actions": [{**button, "block_id": block.get("block_id", "b1")}],
        }
        await self.dispatch(body)

    async def dispatch(self, body: dict[str, Any]) -> None:
        await self.assistant.app.async_dispatch(AsyncBoltRequest(body=body, mode="socket_mode"))


def _blocks(message: dict[str, Any]) -> list[dict[str, Any]]:
    blocks = message.get("blocks") or []
    return list(json.loads(blocks) if isinstance(blocks, str) else blocks)


@pytest.fixture
async def away(platform: Platform, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Away]:
    slack, replies = SlackApi(), []
    monkeypatch.setattr(
        AsyncWebClient,
        "api_call",
        lambda client, method, **kw: slack.api_call(client, method, **kw),
    )

    async def reply(_webhook: Any, body: dict[str, Any]) -> Any:
        replies.append(body)
        return SimpleNamespace(status_code=200, body="ok")

    monkeypatch.setattr("slack_sdk.webhook.async_client.AsyncWebhookClient.send_dict", reply)

    async def authorize(**_: Any) -> AuthorizeResult:
        return AuthorizeResult(
            enterprise_id=None, team_id="T1", bot_token="xoxb-test", bot_id="B1", bot_user_id="UBOT"
        )

    unique = uuid.uuid4().hex[:10]
    member, slack_user = f"away-{unique}", f"U{unique.upper()}"
    bot = SlackBot(id=f"b-{unique}", org_id=ORG, name="Bot", bot_token="xoxb-no", app_token="x")
    assistant = _build_assistant(app, app.state, bot=bot)  # type: ignore[arg-type]
    assistant.app = AsyncApp(
        client=AsyncWebClient(token="xoxb-test"),
        authorize=authorize,
        request_verification_enabled=False,
        process_before_response=True,
    )
    assistant._register_handlers()
    assistant.team_id, assistant._slack_api_ready = "T1", True
    app.state.slack_bot_manager = SimpleNamespace(
        all=lambda: [assistant], for_org=lambda org: [assistant] if org == ORG else []
    )
    owner = DatabaseSessionManager(os.environ["ADMIN_DATABASE_URL"])
    async with owner.session() as session:
        session.add(
            UserModel(
                id=member, name="Away", org_id=ORG, email=f"{member}@example.com", role="developer"
            )
        )
        await session.flush()
        session.add(
            MembershipModel(id=f"mem-{unique}", user_id=member, org_id=ORG, role="developer")
        )
    assert await link_member(app.state.db_manager, member, ORG, slack_user)
    yield Away(platform, owner, slack, assistant, member, slack_user, replies)
    async with owner.session() as session:
        await session.execute(delete(UserModel).where(UserModel.id == member))
    await owner.close()


@postgres_only
async def test_who_left_gets_the_approval_once_and_answers_it_in_slack(away: Away) -> None:
    turn = await away.ask()
    await away.round()
    assert away.cards() == [], "someone at their desk is given a minute"

    await away.minutes_pass()
    await away.round(replicas=4)
    await away.round()
    (card,) = away.cards()
    shown = json.dumps(card["blocks"])
    assert "deploy api" in shown and "Release" in shown and "<!channel>" not in shown

    await away.click(card, "Approve", by="U_SOMEONE")
    assert "Only the person" in away.replies[-1]["text"] and not turn.done()

    await away.click(card, "Approve")
    await asyncio.wait_for(turn, 20)
    assert "Approved" in away.replies[-1]["text"]
    await away.round()
    assert await away.waiting() == []
    assert len(away.cards()) == 1


@postgres_only
async def test_an_answer_given_in_the_cockpit_closes_the_message(away: Away) -> None:
    turn = await away.ask()
    await away.minutes_pass()
    await away.round()
    (row,) = await away.waiting()
    async with live_tab(app, away.session_id, away.headers) as tab:
        tab.send(type="approval", action_id=row.gate_id, approved=False)
        await asyncio.wait_for(turn, 20)
    await away.round(replicas=3)
    (text,) = away.closed()
    assert "Rejected" in text and "deploy api" in text
    assert await away.waiting() == []


@postgres_only
async def test_a_question_answered_in_the_message_goes_on_in_its_own_conversation(
    away: Away,
) -> None:
    turn = await away.ask(question="Which region?")
    await away.minutes_pass()
    await away.round()
    (card,) = away.cards()
    await away.click(card, "b")
    await asyncio.wait_for(turn, 20)
    events = app.state.event_bus.replay_since(away.session_id, 0)[0]
    answers = [e.payload for e in events if e.event_type is EventType.DECISION_SUBMITTED]
    assert [a["selected_options"] for a in answers] == [["b"]]
    await away.click(card, "a")
    assert "already been answered" in away.replies[-1]["text"]


@postgres_only
@pytest.mark.parametrize("linked", [True, False], ids=["a member", "a guest"])
async def test_a_question_asked_in_a_thread_is_answered_in_the_thread(
    away: Away, linked: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    gate, locks = build_backpressure()
    monkeypatch.setattr(app.state, "concurrency_gate", gate, raising=False)
    monkeypatch.setattr(app.state, "session_locks", locks, raising=False)
    registry = app.state.tool_registry

    async def ask_person() -> str:
        return str(await registry._turn_callback("question")("Which?", ["a", "b"], False, None))

    registry.register_dynamic_tool(
        ToolDefinition("ask_person", "Asks.", {"type": "object", "properties": {}}), ask_person
    )
    away.platform.model.steps = [("call", "ask_person", {})]
    away.platform.model.final_text = "Done."
    asker = away.slack_user if linked else f"G{away.slack_user}"
    ts = f"{uuid.uuid4().int % 10**10:010d}.000100"
    event = {
        "type": "app_mention",
        "user": asker,
        "team": "T1",
        "text": "<@UBOT> deploy",
        "ts": ts,
        "channel": "C1",
        "event_ts": ts,
    }
    away.session_id = away.assistant.get_session_id("C1", ts)
    asked = asyncio.create_task(
        away.dispatch(
            {
                "type": "event_callback",
                "team_id": "T1",
                "api_app_id": "A1",
                "event_id": f"Ev{uuid.uuid4().hex}",
                "event": event,
            }
        )
    )
    shown: list[dict[str, Any]] = []
    for _ in range(200):
        messages = away.slack.sent("chat.postMessage") + away.slack.sent("chat.update")
        shown = [
            {"blocks": _blocks(m)} for m in messages if "question_option" in json.dumps(_blocks(m))
        ]
        if shown and await away.waiting():
            break
        await asyncio.sleep(0.05)
    assert shown and await away.waiting(), away.slack.methods()

    await away.click(shown[-1], "b", by=asker, thread=ts)
    assert "Selected *b*" in away.replies[-1]["text"]
    await asyncio.wait_for(asked, 20)


@postgres_only
async def test_who_has_a_page_open_is_told_only_once_they_leave(away: Away) -> None:
    turn = await away.ask()
    await away.minutes_pass()
    async with live_tab(app, away.session_id, away.headers) as tab:
        await tab.snapshot()
        for _ in range(100):
            async with away.owner.session() as session:
                if await session.get(OpenPageModel, (ORG, away.member)):
                    break
            await asyncio.sleep(0.05)
        await away.round()
        assert away.cards() == []
    await away.minutes_pass()
    await away.round()
    assert len(away.cards()) == 1
    turn.cancel()


@postgres_only
@pytest.mark.setting("user_preferences.slack_when_away")
@pytest.mark.parametrize("why", ["switched off", "no longer a member"])
async def test_nothing_is_sent_to_who_does_not_want_it_or_may_not_answer(
    away: Away, why: str
) -> None:
    turn = await away.ask()
    if why == "switched off":
        saved = await away.platform.http.put(
            "/v1/settings/user_preferences",
            json={"overrides": {"slack_when_away": False}},
            headers=away.headers,
        )
        assert saved.status_code == 200, saved.text
    else:
        async with away.owner.session() as session:
            mine = MembershipModel.user_id == away.member
            await session.execute(delete(MembershipModel).where(mine))
            await session.execute(
                update(UserModel).where(UserModel.id == away.member).values(org_id="usage_org")
            )
    await away.minutes_pass()
    await away.round()
    assert away.cards() == []
    turn.cancel()


async def test_the_organizations_webhooks_hear_that_a_turn_waits(
    platform: Platform, monkeypatch: pytest.MonkeyPatch
) -> None:
    heard: list[tuple[str, dict[str, Any]]] = []

    async def emit(_db: Any, _org: str, event: str, payload: dict[str, Any]) -> int:
        if payload["session_id"] == platform.session_id:
            heard.append((event, payload))
        return 0

    monkeypatch.setattr(outbound_webhooks, "emit", emit)
    registry = app.state.tool_registry

    async def ask_person() -> str:
        return str(await registry._turn_callback("question")("Which region?", ["a"], False, None))

    registry.register_dynamic_tool(
        ToolDefinition("ask_person", "Asks.", {"type": "object", "properties": {}}), ask_person
    )
    platform.model.steps = [("call", "ask_person", {})]
    turn = await start_turn(app.state, platform.session_id, "go", author_user_id="dev_user")
    assert turn is not None
    for _ in range(200):
        if heard:
            break
        await asyncio.sleep(0.05)
    ((event, payload),) = heard
    assert event == "turn.needs_input"
    assert (payload["kind"], payload["summary"]) == ("question", "Which region?")
    turn.cancel()
