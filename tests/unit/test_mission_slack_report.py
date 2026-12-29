"""A mission can deliver each run's result to a Slack channel its owner chose."""

from __future__ import annotations

import asyncio
import re
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from api.main import app
from api.services.mission_delivery import schema_problem
from api.services.missions import MissionStore
from api.services.settings import save_org_config
from fastapi.testclient import TestClient
from slack_assistant.assistant import SlackAssistant
from slack_assistant.block_kit import inert_blocks
from slack_assistant.config import SlackAssistantSettings
from slack_assistant.policy import SlackOrgPolicy
from slack_assistant.thread_context import message_text
from slack_sdk.errors import SlackApiError

from specifications.interfaces.automation import MAX_CHAT_BLOCKS, NATIVE_SCHEMAS

HEADERS = {
    "X-Tenant-Org-Id": "test_org",
    "X-Tenant-User-Id": "mission_user",
    "X-User-Role": "admin",
}
BODY = {
    "name": "Nightly audit",
    "instructions": "audit it",
    "triggers": [{"source": "schedule", "schedule": "0 9 * * 1-5"}],
}


def _chat(channel: str) -> dict[str, Any]:
    return {**BODY, "deliveries": [{"kind": "chat", "channel": channel}]}


@pytest.fixture
def client() -> Any:
    with TestClient(app) as c:
        app.state.db_manager = None
        app.state.mission_store = MissionStore(None)
        yield c


def test_a_mission_stores_its_channel_and_rejects_a_malformed_one(client: TestClient) -> None:
    ok = client.post("/v1/missions", json=_chat("C0123ABCD"), headers=HEADERS)
    assert ok.status_code == 200, ok.text
    assert [d["channel"] for d in ok.json()["deliveries"] if d["kind"] == "chat"] == ["C0123ABCD"]
    bad = client.post("/v1/missions", json=_chat("#general"), headers=HEADERS)
    assert bad.status_code == 422


def test_the_channel_must_be_allowed_when_the_organization_restricts_posting(
    client: TestClient,
) -> None:
    async def restrict() -> None:
        await save_org_config(
            None, "restricted_org", "slack", {"outbound_channels": ["COK0001"]}, []
        )

    asyncio.run(restrict())
    headers = {**HEADERS, "X-Tenant-Org-Id": "restricted_org"}
    refused = client.post("/v1/missions", json=_chat("CNOPE001"), headers=headers)
    allowed = client.post("/v1/missions", json=_chat("COK0001"), headers=headers)
    assert refused.status_code == 422
    assert allowed.status_code == 200, allowed.text


def _assistant(policy: SlackOrgPolicy | None = None) -> SlackAssistant:
    async def resolve(_org: str) -> SlackOrgPolicy:
        return policy or SlackOrgPolicy(web_base_url="https://majordome.example")

    assistant = SlackAssistant(
        orchestrator=SimpleNamespace(),  # type: ignore[arg-type]
        settings=SlackAssistantSettings(),
        resolve_slack_policy_fn=resolve,
    )
    client = AsyncMock()
    client.chat_postMessage.return_value = {"ts": "5.5"}
    assistant.app = SimpleNamespace(client=client)  # type: ignore[assignment]
    assistant._slack_api_ready = True
    return assistant


async def test_a_finished_run_is_posted_with_a_link_to_its_session() -> None:
    assistant = _assistant()
    posted = await assistant.post_mission_report(
        org_id="o",
        channel_id="C1",
        mission_name="Nightly audit",
        session_id="session_abc",
        answer="3 findings, none critical.",
        succeeded=True,
    )
    assert posted
    sent = assistant.app.client.chat_postMessage.call_args.kwargs  # type: ignore[attr-defined]
    assert sent["channel"] == "C1" and "Nightly audit" in sent["text"]
    assert "3 findings" in str(sent["blocks"])
    assert "https://majordome.example/chat/session_abc" in str(sent["blocks"])


async def test_a_long_report_is_attached_in_full() -> None:
    assistant = _assistant()
    await assistant.post_mission_report(
        org_id="o",
        channel_id="C1",
        mission_name="Report",
        session_id="session_abc",
        answer="finding " * 1000,
        succeeded=True,
    )
    upload = assistant.app.client.files_upload_v2.call_args.kwargs  # type: ignore[attr-defined]
    assert upload["filename"] == "report.md" and upload["thread_ts"] == "5.5"


async def test_the_outbound_allowlist_is_enforced_at_post_time_too() -> None:
    assistant = _assistant(SlackOrgPolicy(outbound_channels=frozenset({"COK0001"})))
    posted = await assistant.post_mission_report(
        org_id="o",
        channel_id="COTHER001",
        mission_name="m",
        session_id="s",
        answer="x",
        succeeded=True,
    )
    assert posted is False
    assistant.app.client.chat_postMessage.assert_not_called()  # type: ignore[attr-defined]


async def test_the_pull_requests_the_run_opened_are_linked_unless_the_message_does() -> None:
    assistant = _assistant()
    await assistant.post_mission_report(
        org_id="o",
        channel_id="C1",
        mission_name="Rightsizing",
        session_id="session_abc",
        answer="Two changes: [web#7](https://github.com/acme/web/pull/7) and backend #12.",
        succeeded=True,
        pull_requests=["https://github.com/acme/web/pull/7", "https://github.com/acme/api/pull/12"],
    )
    blocks = assistant.app.client.chat_postMessage.call_args.kwargs["blocks"]  # type: ignore[attr-defined]
    context = str(blocks[-1])
    assert "<https://github.com/acme/api/pull/12|acme/api#12>" in context
    assert "acme/web#7" not in context, "a pull request the message links is not repeated"


def _section(text: str) -> dict[str, Any]:
    return {"type": "section", "text": {"type": "mrkdwn", "text": text}}


_BLOCKS: list[dict[str, Any]] = [
    {"type": "header", "text": {"type": "plain_text", "text": "Weekly digest"}},
    {
        "type": "layout",
        "label": "Top",
        "rows": [
            {"items": [{"width": "narrow", "block": _section(name)} for name in ("A1", "B2", "C3")]}
        ],
    },
    {
        "type": "container",
        "title": {"type": "plain_text", "text": "The rest"},
        "child_blocks": [_section("D4")],
    },
    {"type": "carousel", "elements": [{"type": "card", "body": {"type": "mrkdwn", "text": "E5"}}]},
    {"type": "markdown", "text": "F6"},
]


async def _post_blocks(assistant: SlackAssistant, blocks: Any, **kwargs: Any) -> bool:
    return await assistant.post_mission_report(
        org_id="o",
        channel_id="C1",
        mission_name="Digest",
        session_id="session_abc",
        answer="A calm week.",
        succeeded=True,
        custom_blocks=blocks,
        **kwargs,
    )


async def test_the_blocks_a_mission_wrote_are_posted_as_given() -> None:
    assistant = _assistant()
    assert await _post_blocks(assistant, _BLOCKS)
    sent = assistant.app.client.chat_postMessage.call_args.kwargs  # type: ignore[attr-defined]
    assert sent["blocks"][:-1] == _BLOCKS
    assert "https://majordome.example/chat/session_abc" in str(sent["blocks"][-1])
    assert sent["text"] == "Digest: A calm week."


async def test_a_pull_request_the_blocks_link_is_not_repeated() -> None:
    assistant = _assistant()
    url = "https://github.com/acme/api/pull/12"
    await _post_blocks(assistant, [_section(f"<{url}|the change>")], pull_requests=[url])
    sent = assistant.app.client.chat_postMessage.call_args.kwargs  # type: ignore[attr-defined]
    assert "acme/api#12" not in str(sent["blocks"][-1])


@pytest.mark.parametrize("error", ["invalid_blocks", "invalid_arguments", "msg_blocks_too_long"])
async def test_the_text_is_posted_when_slack_refuses_the_blocks(error: str) -> None:
    assistant = _assistant()
    post = assistant.app.client.chat_postMessage  # type: ignore[attr-defined]
    post.side_effect = [SlackApiError("refused", {"error": error}), {"ts": "5.5"}]
    assert await _post_blocks(assistant, _BLOCKS)
    blocks = post.call_args.kwargs["blocks"]
    assert [b["type"] for b in blocks] == ["section", "context"]
    assert "A calm week." in str(blocks)


async def test_the_text_still_links_a_pull_request_only_the_refused_blocks_linked() -> None:
    assistant = _assistant()
    post = assistant.app.client.chat_postMessage  # type: ignore[attr-defined]
    post.side_effect = [SlackApiError("refused", {"error": "invalid_blocks"}), {"ts": "5.5"}]
    url = "https://github.com/acme/api/pull/12"
    assert await _post_blocks(assistant, [_section(f"<{url}|the change>")], pull_requests=[url])
    assert "acme/api#12" in str(post.call_args.kwargs["blocks"][-1])


async def test_another_slack_error_does_not_post_a_second_message() -> None:
    assistant = _assistant()
    post = assistant.app.client.chat_postMessage  # type: ignore[attr-defined]
    post.side_effect = SlackApiError("refused", {"error": "not_in_channel"})
    assert await _post_blocks(assistant, _BLOCKS) is False
    assert post.await_count == 1


def test_a_button_a_mission_wrote_cannot_answer_a_gate() -> None:
    forged = {
        "type": "button",
        "action_id": "approve_action",
        "value": "act_1",
        "url": "https://a.b",
    }
    menu = {"type": "overflow", "action_id": "question_submit"}
    starts_a_workflow = {
        "type": "workflow_button",
        "action_id": "run",
        "workflow": {"trigger": {"url": "https://slack.com/shortcuts/Ft1/x"}},
    }
    blocks = inert_blocks(
        [
            {"type": "section", "accessory": starts_a_workflow},
            {"type": "actions", "block_id": "majordome-session:s1", "elements": [forged, menu]},
            {
                "type": "layout",
                "rows": [{"items": [{"block": {"type": "card", "actions": [forged]}}]}],
            },
            {"type": "actions", "elements": [{"type": "button", "url": "https://a.b"}]},
        ]
    )
    shown = str(blocks)
    for refused in ("approve_action", "question_submit", "majordome-session"):
        assert refused not in shown
    ids = re.findall(r"'action_id': '(\w+)'", shown)
    assert "shortcuts" not in shown, "a button must not start a workflow"
    assert ids == [f"mission_block_{n}" for n in range(5)], "Slack wants them unique"
    assert shown.count("https://a.b") == 3


def test_the_agent_reads_back_what_the_blocks_show() -> None:
    text = message_text({"text": "x", "blocks": _BLOCKS})
    for shown in ("*Weekly digest*", "A1", "B2", "C3", "*The rest*", "D4", "E5", "F6"):
        assert text.count(shown) == 1


def test_blocks_of_any_type_are_accepted_up_to_slacks_limit() -> None:
    schema = NATIVE_SCHEMAS["chat"]
    any_type = [{"type": "some_future_block", "anything": [1, {"a": None}]}]
    assert schema_problem({"text": "x", "blocks": any_type * MAX_CHAT_BLOCKS}, schema) is None
    assert schema_problem({"text": "x", "blocks": any_type * (MAX_CHAT_BLOCKS + 1)}, schema)
    assert schema_problem({"text": "x", "blocks": [{"text": "no type"}]}, schema)
    assert schema_problem({"blocks": any_type}, schema), "the text stays required"
