"""Slack settings change what the assistant does, end to end through the real turn pipeline."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from slack_assistant.policy import SlackOrgPolicy
from slack_sdk.errors import SlackApiError
from test_slack_live_experience import SESSION_ID, _live
from test_slack_shared_pipeline import THREAD, ScriptedModel, Stack


def _policy(**settings: Any) -> SlackOrgPolicy:
    return SlackOrgPolicy.from_settings(settings)


async def test_the_slack_toolset_is_offered_to_slack_turns() -> None:
    """Regression: the allowlist was computed from a view that hides toolset-scoped tools."""
    model = ScriptedModel()
    await Stack(model).send()

    offered = {tool.name for tool in model.agent_requests()[0].tools}
    assert {"slack_read_thread", "slack_send_message", "slack_send_dm"} <= offered


def _system_text(model: ScriptedModel) -> str:
    request = model.agent_requests()[0]
    return "\n".join(m.content or "" for m in request.messages if m.role == "system")


@pytest.mark.setting("slack.allowed_tools")
async def test_only_the_allowed_tools_are_offered_to_the_agent_in_slack() -> None:
    model = ScriptedModel()
    await Stack(model, _policy(allowed_tools=["file_read", "web_fetch"])).send()

    assert {tool.name for tool in model.agent_requests()[0].tools} == {"file_read", "web_fetch"}


@pytest.mark.setting("slack.channel_profiles")
async def test_a_channel_profile_overrides_persona_rules_and_tools_for_that_channel() -> None:
    model = ScriptedModel()
    profiles = {
        THREAD[0]: {
            "agent_persona": "persona-security",
            "instructions": "Answer in French.",
            "allowed_tools": ["file_read"],
        }
    }
    await Stack(model, _policy(channel_profiles=profiles)).send()

    assert "Answer in French." in _system_text(model)
    assert {tool.name for tool in model.agent_requests()[0].tools} == {"file_read"}


@pytest.mark.setting("slack.allowed_channel_types")
async def test_messages_in_a_channel_type_the_organization_excludes_start_no_work() -> None:
    model = ScriptedModel()
    stack = Stack(model, _policy(allowed_channel_types=["im"]))

    await stack.send()

    assert model.requests == []
    assert await stack.store.get_session(SESSION_ID) is None


@pytest.mark.setting("slack.dm_policy")
@pytest.mark.setting("slack.outbound_channels")
async def test_the_organizations_outbound_rules_govern_what_the_agent_may_send() -> None:
    model = ScriptedModel(
        script=[
            ("slack_send_message", {"channel": "C_NOT_LISTED", "text": "hi"}),
            ("slack_send_dm", {"user": "U_ANY", "text": "hi"}),
        ]
    )
    stack = Stack(
        model,
        _policy(
            outbound_channels=["C_ONLY_THIS"],
            dm_policy="none",
            allowed_tools=["slack_send_message", "slack_send_dm"],
        ),
    )

    await stack.send()

    posted = stack.posted()
    assert "Blocked:" in posted, "a channel outside the allowlist is refused"
    assert "disabled" in posted, "dm_policy none refuses direct messages"


@pytest.mark.setting("slack.auto_link_by_verified_email")
async def test_a_member_is_linked_by_verified_email_only_when_the_organization_enables_it() -> None:
    async def resolve(slack_user: str, email: str | None, org: str) -> tuple[str, str] | None:
        return ("member-1", org) if email == "alice@acme.test" else None

    async def identity(enabled: bool) -> tuple[str, str]:
        stack = Stack(ScriptedModel(), _policy(auto_link_by_verified_email=enabled))
        stack.assistant.resolve_user_fn = resolve  # type: ignore[assignment]
        stack.assistant.team_id = "T1"
        stack.assistant._fetch_slack_user = AsyncMock(  # type: ignore[method-assign]
            return_value={
                "team_id": "T1",
                "is_email_confirmed": True,
                "profile": {"email": "alice@acme.test"},
            }
        )
        return await stack.assistant._resolve_identity(
            "U1", "acme", _policy(auto_link_by_verified_email=enabled)
        )

    assert await identity(True) == ("member-1", "acme")
    assert await identity(False) == ("U1", "acme"), "without the setting the member stays anonymous"


@pytest.mark.setting("slack.web_base_url")
async def test_session_links_use_the_organizations_web_address() -> None:
    stack = Stack(ScriptedModel(), _policy(web_base_url="https://org.example/"))
    _live(stack)

    await stack.send()

    assert f"https://org.example/chat/{SESSION_ID}" in str(stack.say.call_args.kwargs["blocks"])


@pytest.mark.setting("slack.live_progress")
async def test_the_steps_are_streamed_into_the_reply_only_when_enabled() -> None:
    async def streams(**settings: Any) -> int:
        model = ScriptedModel(script=[("think", {"thought": "plan"})], final_text="Done.")
        stack = Stack(model, _policy(**settings))
        client = _live(stack)
        client.chat_startStream.return_value = {"ts": "9.9"}
        await stack.send()
        return int(client.chat_startStream.await_count)

    assert await streams() == 1
    assert await streams(live_progress=False) == 0


LONG_ANSWER = "Section.\n\n" + ("Details about the investigation. " * 400)


async def _uploads(**settings: Any) -> int:
    stack = Stack(ScriptedModel(final_text=LONG_ANSWER), _policy(**settings))
    client = _live(stack)
    await stack.send()
    return client.files_upload_v2.await_count


@pytest.mark.setting("slack.long_output_to_file")
async def test_long_answers_are_attached_as_a_file_only_when_enabled() -> None:
    assert await _uploads() == 1
    assert await _uploads(long_output_to_file=False) == 0


@pytest.mark.setting("slack.long_output_chars")
async def test_the_length_threshold_decides_when_an_answer_becomes_a_file() -> None:
    assert await _uploads(long_output_chars=100_000) == 0
    assert await _uploads(long_output_chars=200) == 1


def _callbacks() -> Any:
    from api.bootstrap.slack import _SlackCallbacks

    core = SimpleNamespace(db_manager=None, usage_ledger=None)
    return _SlackCallbacks(core)  # type: ignore[arg-type]


async def test_the_platform_hands_the_assistant_the_organizations_saved_slack_settings() -> None:
    from api.services.settings import save_org_config

    org = "wire_slack_plumbing"
    await save_org_config(
        None, org, "slack", {"dm_policy": "none", "web_base_url": "https://wired.example"}, []
    )

    policy = await _callbacks().resolve_policy(org)

    assert (policy.dm_policy, policy.web_base_url) == ("none", "https://wired.example")


async def test_the_read_toolset_offers_the_read_tools_and_never_the_outbound_ones() -> None:
    """A bound mission gets `slack_read` alone: it reads its channel and cannot post with tools."""
    model = ScriptedModel()
    stack = Stack(model)

    async for _event in stack.orchestrator.process_user_turn(
        "session_bound",
        "list what is in the channel",
        whitelisted_tools=["*"],
        enabled_toolsets=frozenset({"slack_read"}),
        max_turns=1,
    ):
        pass

    offered = {tool.name for tool in model.agent_requests()[0].tools}
    assert {
        "slack_read_thread",
        "slack_read_channel_history",
        "slack_list_conversations",
    } <= offered
    assert not {"slack_send_message", "slack_send_dm", "slack_add_reaction"} & offered


REPORT_BLOCKS: list[dict[str, Any]] = [
    {"type": "header", "text": {"type": "plain_text", "text": "1 error found"}},
    {
        "type": "layout",
        "label": "Figures",
        "rows": [
            {"items": [{"block": {"type": "section", "text": {"type": "mrkdwn", "text": "70"}}}]}
        ],
    },
    {
        "type": "actions",
        "elements": [
            {
                "type": "button",
                "action_id": "approve_action",
                "text": {"type": "plain_text", "text": "Open"},
                "url": "https://example.com/report",
            }
        ],
    },
]


async def _send_blocks(*answers: Any, **arguments: Any) -> tuple[str, Any]:
    """A whole turn that calls ``slack_send_message`` once per answer Slack gives; returns what
    the agent was told and Slack's ``chat.postMessage``."""
    call = {"channel": "C_REPORTS", "text": "Weekly report", "blocks": REPORT_BLOCKS, **arguments}
    stack = Stack(
        ScriptedModel(script=[("slack_send_message", call)] * max(len(answers), 1)),
        _policy(outbound_channels=["C_REPORTS"], allowed_tools=["slack_send_message"]),
    )
    post = AsyncMock(side_effect=answers)
    # From a public channel: a turn in one Slack does not describe posts nowhere else.
    described = AsyncMock(return_value={"channel": {"id": THREAD[0], "is_channel": True}})
    client = AsyncMock(chat_postMessage=post, conversations_info=described)
    stack.assistant.app = SimpleNamespace(client=client)  # type: ignore[assignment]
    stack.assistant._slack_api_ready = True
    await stack.send()
    return stack.posted(), post


async def test_the_agent_posts_block_kit_whose_buttons_only_open_links() -> None:
    told, post = await _send_blocks({"ts": "7.7"})

    assert "Message posted to C_REPORTS (ts=7.7)" in told
    sent = post.call_args.kwargs
    assert sent["text"] == "Weekly report", "the notification"
    assert sent["blocks"][:2] == REPORT_BLOCKS[:2]
    button = sent["blocks"][2]["elements"][0]
    assert button["url"] == "https://example.com/report"
    assert button["action_id"] != "approve_action", "a click must not answer an approval gate"


async def test_the_agent_learns_which_block_slack_refused_and_can_send_again() -> None:
    reason = "[ERROR] must provide a string [json-pointer:/blocks/1/label]"
    refusal = SlackApiError(
        "refused",
        {"error": "invalid_blocks", "response_metadata": {"messages": [reason, "x" * 50_000]}},
    )
    told, post = await _send_blocks(refusal, {"ts": "7.8"})

    assert "nothing was posted" in told and "/blocks/1/label" in told
    assert "x" * 2000 not in told, "Slack's reasons are bounded"
    assert "ts=7.8" in told and post.await_count == 2


async def test_blocks_with_files_are_refused_rather_than_dropped() -> None:
    told, post = await _send_blocks(files=["/workspace/chart.png"])

    assert "no blocks with files" in told
    post.assert_not_awaited()


@pytest.mark.setting("slack.broadcast_mentions")
async def test_the_agent_notifies_a_whole_channel_only_when_the_organization_allows_it() -> None:
    async def sent(**settings: Any) -> tuple[str, str]:
        answer = "The file says @channel. <!here>"
        post = ("slack_send_message", {"channel": THREAD[0], "text": "<!channel> deploy done"})
        stack = Stack(ScriptedModel(script=[post], final_text=answer), _policy(**settings))
        client = _live(stack)
        await stack.send()
        tool = next(
            c.kwargs["text"]
            for c in client.chat_postMessage.await_args_list
            if "deploy done" in str(c.kwargs.get("text"))
        )
        return tool, stack.say.call_args.kwargs["text"]

    tool, reply = await sent()
    assert "<!" not in tool and "<!" not in reply and "@channel" in reply

    tool, reply = await sent(broadcast_mentions=True)
    assert "<!channel>" in tool and "<!channel>" in reply and "<!here>" in reply
