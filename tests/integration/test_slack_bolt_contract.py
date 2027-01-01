"""Slack payloads through the real Bolt app, with a recording Slack client.

Unit tests call the assistant's methods directly, which cannot catch a handler that was never
registered, an event name that is wrong or a payload field that moved. These dispatch payloads
shaped like Slack's own (``tests/fixtures/slack``) through ``AsyncApp`` exactly as Socket Mode
does, against the real turn pipeline with a scripted model. Only Slack's HTTP API is replaced.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from slack_assistant.block_kit import session_block_id
from slack_assistant.bot import SlackBot
from slack_assistant.policy import SlackOrgPolicy
from slack_bolt.async_app import AsyncApp
from slack_bolt.authorization import AuthorizeResult
from slack_bolt.request.async_request import AsyncBoltRequest
from slack_harness import refused_by_slack
from slack_sdk.errors import SlackApiError
from slack_sdk.web.async_client import AsyncWebClient
from slack_sdk.web.async_slack_response import AsyncSlackResponse
from test_slack_shared_pipeline import ScriptedModel, Stack, _wait_for

from specifications.interfaces.llm import ChatMessage
from specifications.interfaces.session import TURN_LIMITS_KEY

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "slack"


def payload(name: str, **overrides: Any) -> dict[str, Any]:
    body = json.loads((FIXTURES / f"{name}.json").read_text())
    body.update(overrides)
    return body


class SlackApi:
    """Stands in for Slack's HTTP API: every call is remembered, and a message or a view over
    Slack's limits is refused as Slack refuses it.

    Bolt hands each listener a copy of the client, so the replacement is installed on the
    ``AsyncWebClient`` class rather than on one instance.
    """

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.refused: list[str] = []
        # What ``users.info`` says of someone, and the error a method answers with.
        self.people: dict[str, dict[str, Any]] = {}
        self.errors: dict[str, str] = {}
        self.files: dict[str, dict[str, Any]] = {}
        self.channels: dict[str, dict[str, Any]] = {}

    async def api_call(
        self, client: AsyncWebClient, api_method: str, **kwargs: Any
    ) -> AsyncSlackResponse:
        sent = kwargs.get("json") or kwargs.get("data") or kwargs.get("params") or {}
        self.calls.append((api_method, dict(sent)))
        channel = str(sent.get("channel") or "C1")
        # A message sent to a person lands in the bot's direct messages with them.
        channel = f"D{channel[1:]}" if channel.startswith("U") else channel
        error = self.errors.get(api_method)
        if api_method.startswith(("chat.", "views.")) and (why := refused_by_slack(sent)):
            self.refused.append(why)
            error = why
        if error:
            raise SlackApiError(error, {"ok": False, "error": error})
        data: dict[str, Any] = {"ok": True, "ts": f"9{len(self.calls)}.0", "channel": channel}
        if api_method == "users.info":
            person = {"id": sent.get("user"), "team_id": "T1"}
            data["user"] = person | self.people.get(str(sent.get("user")), {})
        if api_method == "conversations.info" and channel in self.channels:
            data["channel"] = {"id": channel, **self.channels[channel]}
        if api_method == "files.info":
            data["file"] = self.files.get(str(sent.get("file")), {})
        return AsyncSlackResponse(
            client=client,
            http_verb="POST",
            api_url="https://slack.test/api/",
            req_args={},
            data=data,
            headers={},
            status_code=200,
        )

    def methods(self) -> list[str]:
        return [name for name, _ in self.calls]

    def sent(self, method: str) -> list[dict[str, Any]]:
        return [args for name, args in self.calls if name == method]


class BoltStack:
    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.client = SlackApi()
        monkeypatch.setattr(
            AsyncWebClient,
            "api_call",
            lambda client, api_method, **kwargs: self.client.api_call(client, api_method, **kwargs),
        )
        self.responses: list[dict[str, Any]] = []

        async def authorize(**_: Any) -> AuthorizeResult:
            return AuthorizeResult(
                enterprise_id=None,
                team_id="T1",
                bot_token="xoxb-test",
                bot_id="B1",
                bot_user_id="UBOT",
            )

        self.app = AsyncApp(
            client=AsyncWebClient(token="xoxb-test"),
            authorize=authorize,
            signing_secret="unused",
            request_verification_enabled=False,
            ignoring_self_events_enabled=False,
            process_before_response=True,
        )
        self.stack = Stack(ScriptedModel(final_text="Fixed it."), app=self.app)
        self.assistant = self.stack.assistant
        self.assistant.bot_user_id = "UBOT"
        self.assistant.team_id = "T1"
        self.assistant._slack_api_ready = True
        self.assistant.settings = self.assistant.settings.model_copy(
            update={"slack_web_base_url": "https://majordome.example"}
        )

        async def record_response(webhook: Any, body: dict[str, Any]) -> Any:
            self.responses.append(body)
            return SimpleNamespace(status_code=200, body="ok")

        monkeypatch.setattr(
            "slack_sdk.webhook.async_client.AsyncWebhookClient.send_dict",
            record_response,
            raising=True,
        )

    async def dispatch(self, body: dict[str, Any]) -> Any:
        response = await self.app.async_dispatch(AsyncBoltRequest(body=body, mode="socket_mode"))
        await asyncio.sleep(0)
        return response

    async def settle(self) -> None:
        """Wait for the background work a handler started (a turn runs after the ack)."""
        for task in list(self.assistant._background):
            await asyncio.wait_for(task, 10)


@pytest.fixture
def bolt(monkeypatch: pytest.MonkeyPatch) -> BoltStack:
    return BoltStack(monkeypatch)


@pytest.mark.asyncio
async def test_a_mention_runs_a_turn_and_answers_in_its_thread(bolt: BoltStack) -> None:
    await bolt.dispatch(payload("event_app_mention"))
    await bolt.settle()

    posted = bolt.client.sent("chat.postMessage")
    assert posted, "nothing was posted"
    assert all(args.get("thread_ts") == "1700000000.000100" for args in posted)
    assert "Fixed it." in json.dumps(posted)
    assert "stop_turn" not in json.dumps(posted), "no Stop button: the slash command stops"
    assert "chat.startStream" not in bolt.client.methods(), "a turn without tools is not streamed"


@pytest.mark.asyncio
async def test_a_redelivered_event_is_handled_once(bolt: BoltStack) -> None:
    body = payload("event_app_mention")
    await bolt.dispatch(body)
    await bolt.settle()
    first = len(bolt.client.calls)

    answer = await bolt.dispatch(body)
    await bolt.settle()

    assert answer.status == 200, "acknowledged, so that Slack stops sending it"
    assert len(bolt.client.calls) == first
    assert bolt.assistant._health.redelivered_events == 1
    assert bolt.assistant.quota_counters()["redelivered_events_dropped"] == 1


@pytest.mark.asyncio
async def test_a_direct_message_is_answered(bolt: BoltStack) -> None:
    await bolt.dispatch(payload("event_message_im"))
    await bolt.settle()
    assert "Fixed it." in json.dumps(bolt.client.sent("chat.postMessage"))


def _direct_message(**fields: Any) -> dict[str, Any]:
    body = payload("event_message_im")
    body["event"] = {**body["event"], **fields}
    return body


@pytest.mark.asyncio
async def test_a_direct_message_with_an_image_is_answered(bolt: BoltStack) -> None:
    """Slack sends a message carrying a file as ``file_share``; it used to be dropped as a
    system message, so the person's image (and their words with it) never reached the agent."""
    image = {
        "id": "F1",
        "name": "screenshot.png",
        "mimetype": "image/png",
        "size": 2048,
        "url_private": "https://files.slack.com/files-pri/T1-F1/screenshot.png",
    }
    await bolt.dispatch(_direct_message(subtype="file_share", files=[image], text="what is this?"))
    await bolt.settle()
    assert "Fixed it." in json.dumps(bolt.client.sent("chat.postMessage"))


@pytest.mark.asyncio
async def test_other_system_messages_are_still_ignored(bolt: BoltStack) -> None:
    await bolt.dispatch(_direct_message(subtype="channel_join", text="<@U1> has joined"))
    await bolt.settle()
    assert bolt.client.calls == []


@pytest.mark.asyncio
async def test_messages_from_bots_are_ignored(bolt: BoltStack) -> None:
    await bolt.dispatch(payload("event_message_from_bot"))
    await bolt.settle()
    assert bolt.client.calls == []


@pytest.mark.asyncio
async def test_the_help_command_replies_privately(bolt: BoltStack) -> None:
    await bolt.dispatch(payload("command_majordome"))
    assert bolt.responses and bolt.responses[0]["response_type"] == "ephemeral"
    assert "/majordome new" in bolt.responses[0]["text"]


@pytest.mark.asyncio
async def test_majordome_new_starts_a_thread_and_works_in_it(bolt: BoltStack) -> None:
    body = payload("command_majordome", text="new update the changelog", trigger_id="TRIGGER_NEW_1")
    await bolt.dispatch(body)
    await bolt.settle()

    opening = bolt.client.sent("chat.postMessage")[0]
    assert "asked Majordome: update the changelog" in opening["text"]
    replies = [a for a in bolt.client.sent("chat.postMessage") if a.get("thread_ts")]
    assert replies and "Fixed it." in json.dumps(replies)


@pytest.mark.asyncio
async def test_majordome_status_lists_threads_and_says_when_there_are_none(bolt: BoltStack) -> None:
    await bolt.dispatch(payload("command_majordome", text="status", trigger_id="T_STATUS_1"))
    assert "no Slack threads" in bolt.responses[-1]["text"]

    await bolt.dispatch(payload("event_app_mention"))
    await bolt.settle()
    await bolt.dispatch(payload("command_majordome", text="status", trigger_id="T_STATUS_2"))
    assert "slack_C1_1700000000_000100" in bolt.responses[-1]["text"]


@pytest.mark.asyncio
async def test_the_message_shortcut_works_on_that_message(bolt: BoltStack) -> None:
    await bolt.dispatch(payload("shortcut_ask_majordome"))
    await bolt.settle()

    replies = bolt.client.sent("chat.postMessage")
    assert replies and all(a.get("thread_ts") == "1700000350.000450" for a in replies)
    session = await bolt.stack.store.get_session("slack_C1_1700000350_000450")
    assert session is not None
    assert "deploy job keeps timing out" in (session.conversation_history[0].content or "")


@pytest.mark.asyncio
async def test_opening_the_app_home_publishes_a_view(bolt: BoltStack) -> None:
    await bolt.dispatch(payload("event_app_home_opened"))
    published = bolt.client.sent("views.publish")
    assert published and published[0]["user_id"] == "U1"
    assert published[0]["view"]["type"] == "home"
    assert "not connected yet" in json.dumps(published[0]) and "connect" in json.dumps(published[0])


@pytest.mark.asyncio
async def test_the_stop_command_only_stops_the_callers_own_turn(bolt: BoltStack) -> None:
    model = bolt.stack.model
    model.gate = asyncio.Event()
    cancelled: list[str] = []

    async def cancel_turn(session_id: str) -> None:
        cancelled.append(session_id)

    bolt.assistant.orchestrator.cancel_turn = cancel_turn  # type: ignore[method-assign]
    turn = asyncio.create_task(bolt.dispatch(payload("event_app_mention")))
    await asyncio.wait_for(model.started.wait(), 5)
    await _wait_for(lambda: "slack_C1_1700000000_000100" in bolt.assistant._active_turns)

    try:
        stranger = payload("command_majordome", text="stop", user_id="U2", trigger_id="T_STOP_1")
        await bolt.dispatch(stranger)
        assert cancelled == []
        assert "nothing running" in bolt.responses[-1]["text"]

        await bolt.dispatch(payload("command_majordome", text="stop", trigger_id="T_STOP_2"))
        assert cancelled == ["slack_C1_1700000000_000100"]
    finally:
        model.gate.set()
        await asyncio.wait_for(turn, 10)


def _stop_click(user: str, event_id: str) -> dict[str, Any]:
    body = payload("event_agent_session_stopped", event_id=event_id)
    body["event"] = {**body["event"], "user": user}
    return body


@pytest.mark.asyncio
async def test_slacks_stop_button_stops_the_requesters_turn_and_ends_the_session(
    bolt: BoltStack,
) -> None:
    model = bolt.stack.model
    model.gate = asyncio.Event()
    cancelled: list[str] = []

    async def cancel_turn(session_id: str) -> None:
        cancelled.append(session_id)

    bolt.assistant.orchestrator.cancel_turn = cancel_turn  # type: ignore[method-assign]
    turn = asyncio.create_task(bolt.dispatch(payload("event_app_mention")))
    await asyncio.wait_for(model.started.wait(), 5)
    await _wait_for(lambda: "slack_C1_1700000000_000100" in bolt.assistant._active_turns)

    def statuses() -> list[str]:
        return [args["status"] for args in bolt.client.sent("agents.sessions.setStatus")]

    try:
        await bolt.dispatch(_stop_click("U2", "Ev_STOP_STRANGER"))
        assert cancelled == []
        assert statuses()[-1] == "processing", "a stranger's click leaves the work running"

        await bolt.dispatch(_stop_click("U1", "Ev_STOP_OWNER"))
        assert cancelled == ["slack_C1_1700000000_000100"]
    finally:
        model.gate.set()
        await asyncio.wait_for(turn, 10)

    posted = json.dumps(bolt.client.sent("chat.postMessage"), ensure_ascii=False)
    assert "⏹️ Stopped by <@U1>" in posted and "Fixed it." not in posted
    assert ":stop_button:" not in posted, "shortcodes are not rendered in streamed markdown"
    assert statuses()[-1] == "active", "Slack keeps the session working until the app ends it"

    await bolt.dispatch(_stop_click("U1", "Ev_STOP_IDLE"))
    assert statuses()[-1] == "active", "a stuck indicator with nothing running is cleared"


_ROOT = "1700000000.000100"
_SESSION = "slack_C1_1700000000_000100"


def _in_thread(event_type: str, event_id: str, ts: str, **fields: Any) -> dict[str, Any]:
    """A reply in the thread the mention fixture started (``app_mention`` or ``message``)."""
    body = payload("event_app_mention", event_id=event_id)
    body["event"] = {
        **body["event"],
        "type": event_type,
        "channel_type": "channel",
        "thread_ts": _ROOT,
        "ts": ts,
        **fields,
    }
    return body


async def _running_turn(bolt: BoltStack) -> tuple[asyncio.Task[Any], list[str]]:
    model = bolt.stack.model
    model.gate = asyncio.Event()
    cancelled: list[str] = []

    async def cancel_turn(session_id: str) -> None:
        cancelled.append(session_id)

    bolt.assistant.orchestrator.cancel_turn = cancel_turn  # type: ignore[method-assign]
    turn = asyncio.create_task(bolt.dispatch(payload("event_app_mention")))
    await asyncio.wait_for(model.started.wait(), 5)
    await _wait_for(lambda: _SESSION in bolt.assistant._active_turns)
    return turn, cancelled


@pytest.mark.asyncio
async def test_a_stop_message_stops_the_requesters_turn_and_is_never_queued(
    bolt: BoltStack,
) -> None:
    turn, cancelled = await _running_turn(bolt)
    cleared: list[str] = []

    async def stop_session(session_id: str) -> int:
        cleared.append(session_id)
        return 0

    bolt.assistant._stop_session_fn = stop_session
    try:
        await bolt.dispatch(
            _in_thread("app_mention", "Ev_S1", "1700000501.0", user="U2", text="<@UBOT> stop")
        )
        assert cancelled == [], "only the requester stops the turn"
        note = bolt.client.sent("chat.postEphemeral")[-1]
        assert note["user"] == "U2" and "Nothing of yours" in note["text"]

        await bolt.dispatch(
            _in_thread("message", "Ev_S2", "1700000502.0", user="U1", text="Arrête !")
        )
        assert cancelled == [_SESSION] and cleared == [_SESSION], "a bare stop counts too"
    finally:
        assert bolt.stack.model.gate is not None
        bolt.stack.model.gate.set()
        await asyncio.wait_for(turn, 10)

    posted = json.dumps(bolt.client.sent("chat.postMessage"), ensure_ascii=False)
    assert "Queued" not in posted, "a stop is not a request for after the turn"
    assert len(bolt.stack.model.agent_requests()) == 1


@pytest.mark.asyncio
async def test_a_stop_message_cancels_what_would_resume_a_paused_thread(bolt: BoltStack) -> None:
    """Between two turns, waiting for CI, nothing runs: "stop" still has something to stop."""
    await bolt.dispatch(payload("event_app_mention"))
    await bolt.settle()
    cleared: list[str] = []

    async def stop_session(session_id: str) -> int:
        cleared.append(session_id)
        return 1

    bolt.assistant._stop_session_fn = stop_session
    await bolt.dispatch(_in_thread("message", "Ev_S4", "1700000504.0", user="U2", text="stop"))
    assert cleared == [], "not theirs to stop"
    await bolt.dispatch(_in_thread("message", "Ev_S5", "1700000505.0", user="U1", text="stop"))

    assert cleared == [_SESSION]
    assert "will not resume" in bolt.client.sent("chat.postEphemeral")[-1]["text"]


@pytest.mark.asyncio
async def test_a_bare_stop_with_nothing_running_is_left_to_the_people(bolt: BoltStack) -> None:
    await bolt.dispatch(payload("event_app_mention"))
    await bolt.settle()
    calls = len(bolt.client.calls)

    await bolt.dispatch(_in_thread("message", "Ev_S3", "1700000503.0", user="U2", text="stop"))
    await bolt.settle()

    assert len(bolt.client.calls) == calls, "no note, no turn"


@pytest.mark.setting("slack.thread_follow_ups")
@pytest.mark.asyncio
async def test_a_summary_posted_in_the_thread_without_a_mention_starts_nothing(
    bolt: BoltStack,
) -> None:
    await bolt.dispatch(payload("event_app_mention"))
    await bolt.settle()
    calls = len(bolt.client.calls)

    summary = "Résumé pour l'équipe : Rocky propose de fix le build et de check la config."
    await bolt.dispatch(
        _in_thread("message", "Ev_SUMMARY", "1700000504.0", user="U1", text=summary)
    )
    await bolt.settle()

    assert len(bolt.client.calls) == calls
    assert len(bolt.stack.model.agent_requests()) == 1


def _private(bolt: BoltStack) -> str:
    """Make the bot private; the private session a mention of U1 in the fixture thread gets."""
    bolt.assistant.bot = SlackBot(
        id="b1",
        org_id=bolt.assistant.settings.slack_default_org_id,
        name="Ops",
        bot_token="xoxb-test",
        app_token="xapp-test",
        response_mode="private",
    )
    return bolt.assistant.get_session_id("C1", _ROOT, private_for="U1")


@pytest.mark.asyncio
async def test_a_private_request_runs_in_the_requesters_dm_thread_and_stops_there(
    bolt: BoltStack,
) -> None:
    session = _private(bolt)
    model = bolt.stack.model
    model.gate = asyncio.Event()
    cancelled: list[str] = []

    async def cancel_turn(session_id: str) -> None:
        cancelled.append(session_id)

    bolt.assistant.orchestrator.cancel_turn = cancel_turn  # type: ignore[method-assign]
    turn = asyncio.create_task(bolt.dispatch(payload("event_app_mention")))
    await asyncio.wait_for(model.started.wait(), 5)
    await _wait_for(lambda: session in bolt.assistant._active_turns)
    thread = await bolt.assistant._known_private_thread(session)
    assert thread is not None and thread.dm_channel_id == "D1"

    def stop(user: str, event_id: str) -> dict[str, Any]:
        body = _stop_click(user, event_id)
        body["event"] = {**body["event"], "channel": "D1", "thread_ts": thread.dm_thread_ts}
        return body

    try:
        await bolt.dispatch(stop("U2", "Ev_PRIVATE_STOP_STRANGER"))
        assert cancelled == []
        await bolt.dispatch(stop("U1", "Ev_PRIVATE_STOP_OWNER"))
        assert cancelled == [session]
    finally:
        model.gate.set()
        await asyncio.wait_for(turn, 10)

    posted = bolt.client.sent("chat.postMessage")
    assert posted[0]["channel"] == "U1", "the DM thread opens first"
    assert all(p["channel"] in ("U1", "D1") for p in posted), "nothing posted in the channel"
    assert "chat.postEphemeral" not in bolt.client.methods()
    assert bolt.client.sent("reactions.add")[0]["channel"] == "C1"
    assert "Stopped by <@U1>" in json.dumps(posted, ensure_ascii=False)
    ended = bolt.client.sent("agents.sessions.setStatus")[-1]
    assert (ended["channel_id"], ended["status"]) == ("D1", "active")


@pytest.mark.asyncio
async def test_a_reply_in_the_dm_thread_continues_the_private_session(bolt: BoltStack) -> None:
    session = _private(bolt)
    await bolt.dispatch(payload("event_app_mention"))
    await bolt.settle()
    thread = await bolt.assistant._known_private_thread(session)
    assert thread is not None

    await bolt.dispatch(
        _direct_message(
            thread_ts=thread.dm_thread_ts, ts="1700000200.000100", text="and the staging one?"
        )
    )
    await bolt.settle()

    requests = bolt.stack.model.agent_requests()
    assert len(requests) == 2
    assert "and the staging one?" in json.dumps(requests[-1], default=str)
    answers = [p for p in bolt.client.sent("chat.postMessage") if "Fixed it." in json.dumps(p)]
    assert len(answers) == 2
    assert all((a["channel"], a.get("thread_ts")) == ("D1", thread.dm_thread_ts) for a in answers)


@pytest.mark.asyncio
async def test_connect_and_the_old_pair_reply_privately_with_where_to_connect(
    bolt: BoltStack,
) -> None:
    for index, verb in enumerate(("connect", "pair")):
        await bolt.dispatch(
            payload("command_majordome", text=verb, trigger_id=f"TRIGGER_CONNECT_{index}")
        )
        reply = bolt.responses[-1]
        assert reply["response_type"] == "ephemeral"
        assert "<https://majordome.example/settings/slack|" in reply["text"]
        assert "Connect Slack" in reply["text"]


def _dm_change(subtype: str, event_id: str, **message: Any) -> dict[str, Any]:
    """An edit or deletion in a direct message thread, as Slack delivers it."""
    body = payload("event_app_mention", event_id=event_id)
    asked = {"type": "message", "user": "U1", "ts": _ROOT, "thread_ts": _ROOT}
    before = {**asked, "text": "fix the build"}
    body["event"] = {
        "type": "message",
        "subtype": subtype,
        "channel": "D1",
        "channel_type": "im",
        "event_ts": "1700000600.0",
        "ts": "1700000600.0",
        "previous_message": before,
        **(
            {"message": {**before, **message, "edited": {"ts": "1700000600.0"}}}
            if subtype == "message_changed"
            else {"deleted_ts": _ROOT}
        ),
    }
    return body


async def test_an_edited_request_in_a_dm_thread_runs_again(bolt: BoltStack) -> None:
    """Bolt's assistant acknowledges these in its threads without telling anyone."""
    await bolt.dispatch(_direct_message(text="fix the build", ts=_ROOT, thread_ts=_ROOT))
    await bolt.settle()

    await bolt.dispatch(_dm_change("message_changed", "Ev_EDIT", text="fix the lint too"))
    await bolt.settle()

    requests = bolt.stack.model.agent_requests()
    assert len(requests) == 2 and "fix the lint too" in str(requests[-1].messages[-1].content)


async def test_deleting_the_request_in_a_dm_thread_stops_its_turn(bolt: BoltStack) -> None:
    model = bolt.stack.model
    model.gate = asyncio.Event()
    cancelled: list[str] = []

    async def cancel_turn(session_id: str) -> None:
        cancelled.append(session_id)

    bolt.assistant.orchestrator.cancel_turn = cancel_turn  # type: ignore[method-assign]
    turn = asyncio.create_task(
        bolt.dispatch(_direct_message(text="fix the build", ts=_ROOT, thread_ts=_ROOT))
    )
    await asyncio.wait_for(model.started.wait(), 5)
    try:
        await bolt.dispatch(_dm_change("message_deleted", "Ev_DEL"))
        await _wait_for(lambda: bool(cancelled))
    finally:
        model.gate.set()
        await asyncio.wait_for(turn, 10)


async def test_slacks_stop_button_stops_a_turn_this_replica_only_knows_from_the_record(
    bolt: BoltStack,
) -> None:
    """After a restart, or for work the platform started: no Slack request waits on it."""
    await bolt.dispatch(payload("event_app_mention"))
    await bolt.settle()
    store, cancelled, cleared = bolt.stack.store, [], []
    record = await store.get_session(_SESSION)
    assert record is not None
    record.is_processing = True
    await store.update_session(record)

    async def cancel_turn(session_id: str) -> None:
        cancelled.append(session_id)

    async def stop_session(session_id: str) -> int:
        cleared.append(session_id)
        return 0

    bolt.assistant.orchestrator.cancel_turn = cancel_turn  # type: ignore[method-assign]
    bolt.assistant._stop_session_fn = stop_session

    await bolt.dispatch(_stop_click("U2", "Ev_STOP_STRANGER"))
    statuses = bolt.client.sent("agents.sessions.setStatus")
    assert cancelled == [] and statuses[-1]["status"] == "processing"

    await bolt.dispatch(_stop_click("U1", "Ev_STOP_OWNER"))
    statuses = bolt.client.sent("agents.sessions.setStatus")
    assert cancelled == cleared == [_SESSION] and statuses[-1]["status"] == "active"


@pytest.mark.setting("slack.allowed_channel_types")
@pytest.mark.parametrize(
    ("slack_says", "runs"),
    [
        ({"is_channel": True, "is_private": False}, True),
        ({"is_channel": True, "is_private": True}, False),
        ({"is_group": True, "is_mpim": True, "is_private": True}, False),
        (None, False),
    ],
)
async def test_a_mention_is_held_to_the_allowed_kinds_of_conversation(
    bolt: BoltStack, slack_says: dict[str, Any] | None, runs: bool
) -> None:
    """A mention does not say what kind of channel it is in: Slack is asked."""

    async def policy(_org: str) -> SlackOrgPolicy:
        return SlackOrgPolicy(allowed_channel_types=["public", "im"])

    bolt.assistant._resolve_slack_policy_fn = policy
    if slack_says is not None:
        bolt.client.channels["C1"] = slack_says

    await bolt.dispatch(payload("event_app_mention"))
    await bolt.settle()

    assert bool(bolt.stack.model.agent_requests()) is runs
    notes = [str(note["text"]) for note in bolt.client.sent("chat.postEphemeral")]
    assert any("what kind of conversation" in note for note in notes) is (slack_says is None)


@pytest.mark.parametrize("writes", [True, False])
@pytest.mark.parametrize("direct", [True, False])
async def test_a_linked_viewer_gets_no_way_to_publish(
    bolt: BoltStack, direct: bool, writes: bool
) -> None:
    async def resolve_user(slack_user_id: str, email: str | None, org_id: str) -> tuple[str, str]:
        return "member-ada", org_id

    async def member_writes(org_id: str, member_id: str) -> bool:
        return writes

    bolt.assistant.resolve_user_fn = resolve_user
    bolt.assistant._member_writes_fn = member_writes

    await bolt.dispatch(_direct_message(text="push it") if direct else payload("event_app_mention"))
    await bolt.settle()

    offered = {tool.name for tool in bolt.stack.model.agent_requests()[0].tools}
    assert ("git_push" in offered) is writes


@pytest.mark.parametrize(
    ("author", "stops"),
    [("guest", True), ("member-grace", False)],
)
async def test_the_requester_of_a_turn_from_before_the_upgrade_can_still_stop_it(
    bolt: BoltStack, author: str, stops: bool
) -> None:
    """A session that kept no record of whose its turn is, where the platform wrote last (CI
    reported). A member who wrote from the web app since still comes first."""
    await bolt.dispatch(payload("event_app_mention"))
    await bolt.settle()
    store, cancelled = bolt.stack.store, []
    record = await store.get_session(_SESSION)
    assert record is not None
    record.metadata = {k: v for k, v in record.metadata.items() if k != TURN_LIMITS_KEY}
    writer = record.tenant_user_id if author == "guest" else author
    record.conversation_history.append(
        ChatMessage("user", "A check failed on the pull request.", author_user_id=writer)
    )
    record.is_processing = True
    await store.update_session(record)

    async def cancel_turn(session_id: str) -> None:
        cancelled.append(session_id)

    async def stop_session(session_id: str) -> int:
        return 0

    bolt.assistant.orchestrator.cancel_turn = cancel_turn  # type: ignore[method-assign]
    bolt.assistant._stop_session_fn = stop_session
    await bolt.dispatch(_stop_click("U1", "Ev_STOP_OLD"))

    assert bool(cancelled) is stops


async def test_a_stop_from_slack_names_the_subagents_it_leaves_running(bolt: BoltStack) -> None:
    async def left_running(session_id: str) -> list[str]:
        return ["researcher", "<!channel> reviewer", *["tester"] * 9]

    bolt.assistant._left_running_fn = left_running
    turn, cancelled = await _running_turn(bolt)
    try:
        await bolt.dispatch(_in_thread("message", "Ev_S6", "1700000506.0", user="U1", text="stop"))
        assert cancelled == [_SESSION]
    finally:
        assert bolt.stack.model.gate is not None
        bolt.stack.model.gate.set()
        await asyncio.wait_for(turn, 10)

    posted = [str(m.get("text")) for m in bolt.client.sent("chat.postMessage")]
    (notice,) = [text for text in posted if "Stopped by" in text]
    assert "Still running in the background: researcher, " in notice
    assert "and 6 more" in notice and "<!channel>" not in notice

    async def stop_session(session_id: str) -> int:
        return 1

    bolt.assistant._stop_session_fn = stop_session
    await bolt.dispatch(_in_thread("message", "Ev_S7", "1700000507.0", user="U1", text="stop"))
    note = bolt.client.sent("chat.postEphemeral")[-1]["text"]
    assert "will not resume" in note and "Still running in the background" in note

    await bolt.dispatch(payload("command_majordome", text="stop", trigger_id="T_STOP_9"))
    assert "nothing running" in bolt.responses[-1]["text"]
    assert "background" not in bolt.responses[-1]["text"]


async def test_a_top_level_dm_stop_reaches_a_turn_this_replica_only_knows_from_the_record(
    bolt: BoltStack,
) -> None:
    """A woken or restarted turn of an earlier DM thread: ``stop`` is typed below, not in it."""
    await bolt.dispatch(_direct_message(text="fix the build", ts=_ROOT, thread_ts=_ROOT))
    await bolt.settle()
    store, cancelled = bolt.stack.store, []
    session_id = bolt.assistant.get_session_id("D1", _ROOT)
    record = await store.get_session(session_id)
    assert record is not None
    record.is_processing = True
    await store.update_session(record)

    async def cancel_turn(session_id: str) -> None:
        cancelled.append(session_id)

    async def stop_session(session_id: str) -> int:
        return 0

    bolt.assistant.orchestrator.cancel_turn = cancel_turn  # type: ignore[method-assign]
    bolt.assistant._stop_session_fn = stop_session

    stop = _direct_message(text="stop", ts="1700000700.0")
    await bolt.dispatch({**stop, "event_id": "Ev_TOP_STOP"})

    assert cancelled == [session_id]


def _answer_click(block: dict[str, Any], thread_ts: str, message_ts: str) -> dict[str, Any]:
    """The requester's click on the first option of a question posted in their direct messages."""
    return {
        "type": "block_actions",
        "team": {"id": "T1"},
        "user": {"id": "U1", "team_id": "T1"},
        "api_app_id": "A1",
        "channel": {"id": "D1"},
        "container": {"thread_ts": thread_ts, "message_ts": message_ts},
        "response_url": "https://slack.test/response",
        "trigger_id": "t-answer",
        "actions": [block["elements"][0] | {"block_id": block.get("block_id", "")}],
    }


def _asked_with_buttons(bolt: BoltStack) -> list[dict[str, Any]]:
    return [
        block
        for message in bolt.client.sent("chat.postMessage")
        for block in (
            json.loads(message["blocks"])
            if isinstance(message.get("blocks"), str)
            else message.get("blocks") or []
        )
        if block.get("type") == "actions"
    ]


@pytest.mark.asyncio
async def test_a_continued_direct_message_is_one_conversation_in_every_thread_under_it(
    bolt: BoltStack,
) -> None:
    model = bolt.stack.model
    first, second = "1700000100.000200", "1700000160.000200"
    session = bolt.assistant.get_session_id("D1", first)
    await bolt.dispatch(
        _direct_message(text="the earlier subject", ts=first) | {"event_id": "Ev_1"}
    )
    await bolt.settle()

    model.script = [("ask_question", {"question": "Which database?", "options": ["pg", "no"]})]
    turn = asyncio.create_task(
        bolt.dispatch(_direct_message(text="add persistence", ts=second) | {"event_id": "Ev_2"})
    )
    await _wait_for(lambda: bool(_asked_with_buttons(bolt)))
    (buttons,) = _asked_with_buttons(bolt)
    await bolt.dispatch(_answer_click(buttons, second, "9.0"))
    await asyncio.wait_for(turn, 10)
    await bolt.settle()
    assert "Only the person who asked" not in json.dumps(bolt.responses)

    await bolt.dispatch(
        _direct_message(text="detail that", ts="1700000200.000200", thread_ts=second)
        | {"event_id": "Ev_3"}
    )
    await bolt.settle()
    assert "the earlier subject" in json.dumps(model.agent_requests()[-1].messages, default=str)

    cancelled: list[str] = []

    async def cancel_turn(session_id: str) -> None:
        cancelled.append(session_id)

    bolt.assistant.orchestrator.cancel_turn = cancel_turn  # type: ignore[method-assign]
    model.gate = asyncio.Event()
    model.started.clear()
    turn = asyncio.create_task(
        bolt.dispatch(
            _direct_message(text="go on", ts="1700000260.000200", thread_ts=second)
            | {"event_id": "Ev_4"}
        )
    )
    await asyncio.wait_for(model.started.wait(), 5)
    await _wait_for(lambda: session in bolt.assistant._active_turns)
    stop = _stop_click("U1", "Ev_DM_STOP")
    stop["event"] = {**stop["event"], "channel": "D1", "thread_ts": second}
    try:
        await bolt.dispatch(stop)
        assert cancelled == [session]
    finally:
        model.gate.set()
        await asyncio.wait_for(turn, 10)


@pytest.mark.asyncio
async def test_a_private_question_answered_after_a_restart_continues_in_its_session(
    bolt: BoltStack,
) -> None:
    session = _private(bolt)
    await bolt.dispatch(payload("event_app_mention"))
    await bolt.settle()
    thread = await bolt.assistant._known_private_thread(session)
    assert thread is not None

    async def stored_question(*_: Any) -> str:
        return "You asked which database; the answer is pg."

    bolt.assistant._answer_stored_question_fn = stored_question
    # Nothing in memory after the restart: the click carries only what its message holds.
    block = {
        "block_id": session_block_id(session),
        "elements": [
            {
                "type": "button",
                "text": {"type": "plain_text", "text": "pg"},
                "action_id": "question_option_select_0",
                "value": "q1:pg",
            }
        ],
    }
    await bolt.dispatch(_answer_click(block, thread.dm_thread_ts, "9.0"))
    await _wait_for(lambda: len(bolt.stack.model.agent_requests()) == 2)
    await bolt.settle()

    resumed = json.dumps(bolt.stack.model.agent_requests()[-1].messages, default=str)
    assert "the answer is pg" in resumed
    record = await bolt.stack.store.get_session(session)
    assert record is not None
    assert "the answer is pg" in json.dumps(record.conversation_history, default=str)
    answer = bolt.client.sent("chat.postMessage")[-1]
    assert (answer["channel"], answer.get("thread_ts")) == ("D1", thread.dm_thread_ts)
