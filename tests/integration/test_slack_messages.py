"""What a thread is shown, through the real Bolt app and a Slack that refuses what is over its
limits: long plans and questions, answers with many diffs, and what a click brings back."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from slack_assistant.policy import SlackOrgPolicy
from slack_assistant.turn_stream import TurnOutcome, TurnView
from slack_harness import make_slack, refused_by_slack
from slack_sdk.errors import SlackApiError
from slack_sdk.web.async_client import AsyncWebClient
from test_slack_bolt_contract import _SESSION, BoltStack, payload
from test_slack_shared_pipeline import _wait_for

from specifications.interfaces.agent import AgentEvent, AgentOrchestratorProtocol
from specifications.interfaces.event_payloads import ApprovalRequiredPayload
from specifications.interfaces.turn_marks import open_gates


def _say(slack: StrictSlack) -> Any:
    async def say(**message: Any) -> Any:
        client = slack.app.client
        return await client.chat_postMessage(channel="C1", **message)

    return say


class StrictSlack(BoltStack):
    """The Bolt stack, its Slack refusing oversized messages and remembering uploads."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        super().__init__(monkeypatch)
        self.uploads: list[dict[str, Any]] = []

        async def upload(_client: AsyncWebClient, **kwargs: Any) -> dict[str, Any]:
            self.uploads.append(kwargs)
            return {"ok": True}

        monkeypatch.setattr(AsyncWebClient, "files_upload_v2", upload)

    def messages(self) -> list[dict[str, Any]]:
        return self.client.sent("chat.postMessage")

    def blocks(self, kind: str) -> list[dict[str, Any]]:
        return [b for m in self.messages() for b in _blocks(m) if b.get("type") == kind]


def _blocks(message: dict[str, Any]) -> list[dict[str, Any]]:
    blocks = message.get("blocks") or []
    return json.loads(blocks) if isinstance(blocks, str) else blocks


def _click(action: dict[str, Any], **more: Any) -> dict[str, Any]:
    return {
        "type": "block_actions",
        "team": {"id": "T1"},
        "user": {"id": "U1", "team_id": "T1"},
        "api_app_id": "A1",
        "channel": {"id": "C1"},
        "container": {"thread_ts": "1700000000.000100", "message_ts": "9.0"},
        "response_url": "https://slack.test/response",
        "trigger_id": f"t{action.get('action_id')}",
        "actions": [action],
        **more,
    }


async def _asked(slack: StrictSlack, name: str, arguments: dict[str, Any]) -> asyncio.Task[Any]:
    """A mention whose turn calls ``name``; returns once the thread was asked."""
    slack.stack.model.script = [(name, arguments)]
    slack.stack.model.final_text = None
    turn = asyncio.create_task(slack.dispatch(payload("event_app_mention")))
    await _wait_for(lambda: bool(slack.blocks("actions")))
    return turn


async def test_a_very_long_plan_is_shown_cut_with_the_whole_text_attached(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    slack = StrictSlack(monkeypatch)
    plan = "Step one of the plan.\n" * 900 + "THE LAST STEP"
    turn = await _asked(
        slack,
        "request_approval",
        {"action_type": "deploy", "description": plan, "risk_level": "high"},
    )

    (section,) = [b for b in slack.blocks("section") if "Approval Required" in b["text"]["text"]]
    assert "Step one of the plan." in section["text"]["text"]
    assert "Attached below: request.md" in section["text"]["text"]
    (actions,) = slack.blocks("actions")
    assert actions["elements"][0]["text"]["text"] == "Approve deploy"
    assert _SESSION in actions["block_id"], "a click finds its session on any replica"
    await _wait_for(lambda: bool(slack.uploads))
    assert slack.uploads[0]["content"].endswith("THE LAST STEP")

    await slack.dispatch(_click(actions["elements"][0] | {"block_id": actions["block_id"]}))
    await asyncio.wait_for(turn, 10)
    await slack.settle()
    assert not slack.client.refused


@pytest.mark.parametrize("multi", [False, True])
async def test_long_and_numerous_options_reach_the_agent_whole(
    monkeypatch: pytest.MonkeyPatch, multi: bool
) -> None:
    slack = StrictSlack(monkeypatch)
    options = [f"Option {n}: " + "rebuild the index " * 12 + f"end{n}" for n in range(23)]
    turn = await _asked(
        slack,
        "ask_question",
        {
            "question": "Which way? " + "context " * 800,
            "options": options,
            "is_multi_select": multi,
        },
    )
    assert not slack.client.refused
    elements = [e for b in slack.blocks("actions") for e in b["elements"]]

    if multi:
        groups = [e for e in elements if e["type"] == "checkboxes"]
        assert [len(g["options"]) for g in groups] == [10, 10, 3]
        ticked = [groups[0]["options"][1], groups[2]["options"][2]]
        state = {
            "values": {
                "b": {
                    groups[0]["action_id"]: {"selected_options": ticked[:1]},
                    groups[2]["action_id"]: {"selected_options": ticked[1:]},
                }
            }
        }
        (submit,) = [e for e in elements if e.get("action_id") == "question_submit"]
        await slack.dispatch(_click(submit, state=state))
        chosen = [options[1], options[22]]
    else:
        buttons = [e for e in elements if e["action_id"].startswith("question_option")]
        assert len(buttons) == 23
        await slack.dispatch(_click(buttons[14]))
        chosen = [options[14]]

    await asyncio.wait_for(turn, 10)
    await slack.settle()
    seen = str([m.content for m in slack.stack.model.agent_requests()[-1].messages])
    for option in chosen:
        assert option in seen, "the answer the agent receives is not cut"


async def test_a_gate_slack_refuses_still_says_where_to_answer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    slack = StrictSlack(monkeypatch)
    recorded = slack.client.api_call

    async def no_buttons(client: AsyncWebClient, api_method: str, **kwargs: Any) -> Any:
        sent = kwargs.get("json") or kwargs.get("data") or kwargs.get("params") or {}
        if "approve_action" in json.dumps(sent, default=str):
            raise SlackApiError("invalid_blocks", {"ok": False, "error": "invalid_blocks"})
        return await recorded(client, api_method, **kwargs)

    slack.client.api_call = no_buttons  # type: ignore[method-assign]
    slack.stack.model.script = [
        ("request_approval", {"action_type": "deploy", "description": "x", "risk_level": "high"})
    ]
    slack.stack.model.final_text = None
    turn = asyncio.create_task(slack.dispatch(payload("event_app_mention")))

    def note() -> list[str]:
        return [m["text"] for m in slack.messages() if "could not show it here" in m["text"]]

    await _wait_for(lambda: bool(note()))
    assert f"https://majordome.example/chat/{_SESSION}" in note()[0]
    record = await slack.stack.store.get_session(_SESSION)
    assert record is not None
    for action_id in open_gates(record):
        await slack.assistant.orchestrator.submit_human_approval(_SESSION, action_id, True)
    await asyncio.wait_for(turn, 10)
    assert any("DONE" in str(m.get("text")) for m in slack.messages()), "the watcher goes on"


class _Editing(AgentOrchestratorProtocol):
    """A turn that changes ``files`` files and then answers."""

    def __init__(self, answer: str, files: int) -> None:
        self.answer, self.files = answer, files

    async def submit_human_approval(self, session_id: str, action_id: str, approved: bool) -> None:
        return None

    async def submit_question_answer(
        self,
        session_id: str,
        question_id: str,
        selected_options: list[str],
        custom_text: str | None = None,
    ) -> None:
        return None

    async def cancel_turn(self, session_id: str) -> None:
        return None

    def process_user_turn(
        self, session_id: str, user_message: str, *args: Any, **kwargs: Any
    ) -> AsyncIterator[AgentEvent]:
        async def events() -> AsyncIterator[AgentEvent]:
            for n in range(self.files):
                change = {"path": f"src/f{n}.py", "diff_content": "-a\n+b", "additions": 1}
                yield AgentEvent("file_diff", session_id, {**change, "deletions": 1})
            yield AgentEvent("thought", session_id, {"delta": self.answer, "is_reasoning": False})

        return events()


async def _answered(
    answer: str, files: int, *, to_file: bool = True, refuses: str = ""
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """The messages Slack accepted and the files uploaded for one turn."""
    posted: list[dict[str, Any]] = []
    uploads: list[dict[str, Any]] = []

    async def say(**message: Any) -> dict[str, str]:
        why = refused_by_slack(message)
        if refuses and refuses in json.dumps(message.get("blocks") or ""):
            why = "invalid_blocks"
        if why:
            raise SlackApiError(why, {"ok": False, "error": why})
        posted.append(message)
        return {"ts": "9.9"}

    async def policy(_org: str) -> SlackOrgPolicy:
        return SlackOrgPolicy(long_output_to_file=to_file, web_base_url="https://m.example")

    async def upload(**kwargs: Any) -> None:
        uploads.append(kwargs)

    assistant = make_slack(_Editing(answer, files), resolve_slack_policy_fn=policy)
    assistant._slack_api_ready = True
    assistant.app = MagicMock(client=AsyncMock(files_upload_v2=upload))
    await assistant.process_incoming_request(
        channel_id="C1", thread_ts="1.0", raw_text="go", say_fn=say, user_id="U1"
    )
    return posted, uploads


def _everything(posted: list[dict[str, Any]], uploads: list[dict[str, Any]]) -> str:
    return "".join(str(m.get("text")) for m in posted) + "".join(
        str(u.get("content")) for u in uploads
    )


@pytest.mark.parametrize("to_file", [True, False])
@pytest.mark.parametrize(("length", "files"), [(10_000, 1), (40, 60), (10_000, 60)])
async def test_an_answer_with_changes_reaches_the_thread(
    length: int, files: int, to_file: bool
) -> None:
    answer = ("The report says so. " * (length // 20 + 1))[:length] + " LAST WORDS"

    posted, uploads = await _answered(answer, files, to_file=to_file)

    assert "LAST WORDS" in _everything(posted, uploads)
    assert "could not post" not in _everything(posted, uploads)
    shown = json.dumps([m.get("blocks") for m in posted]) + _everything(posted, uploads)
    assert "src/f0.py" in shown
    if files == 60:
        assert "src/f59.py" in shown or "more changed files are not shown" in shown


async def test_an_answer_slack_refuses_leaves_a_link_to_it() -> None:
    posted, _ = await _answered("short", 2, refuses="src/f0.py")

    assert "could not post all of my answer" in posted[-1]["text"]
    assert "https://m.example/chat/" in posted[-1]["text"]


async def test_an_approval_of_a_push_names_the_repository_and_branch_and_attaches_the_change(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    slack = StrictSlack(monkeypatch)
    command = "git push origin " + "x" * 900
    request: ApprovalRequiredPayload = {
        "action_id": "ap_1",
        "action_type": "git_push",
        "command_or_path": command[:499] + "…",
        "risk_level": "high",
        "arguments": {"command": command, "branch": "fix/login"},
        "diff": "-old\n+new <!channel>",
        "repository": "acme/api",
    }
    view = TurnView(
        _SESSION, "C1", "1.0", "U1", _say(slack), None, TurnOutcome(), org_id="default_org"
    )

    await slack.assistant._render_approval(dict(request), view)

    (section,) = [b["text"]["text"] for b in slack.blocks("section")]
    assert "Repository `acme/api` · Branch `fix/login`" in section
    assert "<!channel>" not in section
    assert [u["filename"] for u in slack.uploads] == ["call.txt", "change.diff"]
    assert slack.uploads[0]["content"] == command, "nobody approves a command cut short"


@pytest.mark.parametrize("text", ["Ship it <@U9> <!channel>", "word " * 400 + "LAST WORDS"])
@pytest.mark.parametrize(
    ("asked", "arguments"),
    [
        ("forge_issues: comment", {"action": "comment", "number": "12"}),
        ("github_api: POST /repos/acme/api/issues/12/comments", {"method": "POST"}),
    ],
)
async def test_an_approval_shows_the_text_a_call_would_post(
    monkeypatch: pytest.MonkeyPatch, asked: str, arguments: dict[str, str], text: str
) -> None:
    """It is posted under the member's name: they read it before they approve."""
    slack = StrictSlack(monkeypatch)
    request: ApprovalRequiredPayload = {
        "action_id": "ap_2",
        "action_type": asked.partition(":")[0],
        "command_or_path": asked,
        "risk_level": "high",
        "arguments": {**arguments, "body": text},
        "repository": "acme/api",
    }
    view = TurnView(
        _SESSION, "C1", "1.0", "U1", _say(slack), None, TurnOutcome(), org_id="default_org"
    )

    await slack.assistant._render_approval(dict(request), view)

    (section,) = [b["text"]["text"] for b in slack.blocks("section")]
    assert arguments.get("number", "POST") in section
    assert "<@U9>" not in section and "<!channel>" not in section
    if len(text) < 100:
        assert "body: Ship it &lt;@U9&gt; &lt;!channel&gt;" in section
        assert slack.uploads == []
    else:
        assert "body: word word" in section and "Attached below: call.txt" in section
        (upload,) = slack.uploads
        assert text in upload["content"]


def _sent_form(view: dict[str, Any], answer: str, user: str) -> dict[str, Any]:
    """The submission Slack sends when ``user`` fills the form the app opened and sends it."""
    (field,) = [block for block in view["blocks"] if block["type"] == "input"]
    state = {field["block_id"]: {field["element"]["action_id"]: {"value": answer}}}
    return {
        "type": "view_submission",
        "team": {"id": "T1"},
        "user": {"id": user, "team_id": "T1"},
        "api_app_id": "A1",
        "trigger_id": f"submit-{user}",
        "view": {**view, "id": "V1", "state": {"values": state}},
    }


async def test_a_free_answer_typed_in_the_other_form_reaches_the_agent_from_its_asker_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    slack = StrictSlack(monkeypatch)
    question = "Which database? " + "context " * 800
    turn = await _asked(slack, "ask_question", {"question": question, "options": ["a", "b"]})
    (asked,) = [m for m in slack.messages() if any(b["type"] == "actions" for b in _blocks(m))]
    (other,) = [
        e
        for b in slack.blocks("actions")
        for e in b["elements"]
        if e["action_id"] == "question_other"
    ]
    click = _click(other, message={"ts": "9.0", "blocks": _blocks(asked)})

    async def opens_and_sends(user: str, answer: str) -> None:
        opened = len(slack.client.sent("views.open"))
        clicked = {"user": {"id": user, "team_id": "T1"}, "trigger_id": f"other-{user}"}
        await slack.dispatch(click | clicked)
        await _wait_for(lambda: len(slack.client.sent("views.open")) > opened)
        view = slack.client.sent("views.open")[-1]["view"]
        view = json.loads(view) if isinstance(view, str) else view
        await slack.dispatch(_sent_form(view, answer, user))

    await opens_and_sends("U2", "drop the database")
    await asyncio.sleep(0.2)
    assert not turn.done() and not slack.client.sent("chat.update"), "not theirs to answer"

    await opens_and_sends("U1", "  neither: keep SQLite  ")
    await asyncio.wait_for(turn, 10)
    await slack.settle()

    form = str(slack.client.sent("views.open")[-1]["view"])
    assert "Which database?" in form
    assert not slack.client.refused, "the long question fits the form"
    seen = str([m.content for m in slack.stack.model.agent_requests()[-1].messages])
    assert "neither: keep SQLite" in seen and "drop the database" not in seen
    (card,) = [c for c in slack.client.sent("chat.update") if c["text"] == "Answered"]
    assert "Answered by <@U1>: neither: keep SQLite" in json.dumps(card["blocks"])
