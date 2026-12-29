"""Slack across replicas and restarts: what one replica knows of a thread, any other one knows."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from agent_core.context import ExecutionContext, current_execution_ctx
from agent_core.tools.registry import ToolRegistry
from api.store import InMemorySessionStore
from slack_assistant.assistant import SlackAssistant
from slack_assistant.bot import SlackBot
from slack_assistant.config import SlackAssistantSettings
from slack_assistant.policy import SlackOrgPolicy

from specifications.interfaces.session import SessionRecord, SessionSource

ORG = "org_replicas"
PRIVATE_CHANNEL = "G_PLANS"
CHANNELS = {
    PRIVATE_CHANNEL: {"id": PRIVATE_CHANNEL, "is_group": True, "is_private": True},
    "C_PUBLIC": {"id": "C_PUBLIC", "is_channel": True, "is_member": True},
}
USERS = [
    {"id": "U_ALICE", "name": "alice", "profile": {"email": "alice@corp.example"}},
    {"id": "U_BOB", "name": "bob", "profile": {"email": "bob@corp.example"}},
]


class _Socket:
    """A Socket Mode handler whose connection opens and stays open."""

    client = None

    async def start_async(self) -> None:
        await asyncio.sleep(0)

    async def close_async(self) -> None:
        return None


def _bot(org: str = ORG) -> SlackBot:
    return SlackBot(
        id="replica-bot-1", org_id=org, name="Bot", bot_token="xoxb-not-real", app_token="xapp-no"
    )


def _slack_client() -> MagicMock:
    async def info(channel: str) -> dict[str, Any]:
        if channel not in CHANNELS:
            raise RuntimeError("channel_not_found")
        return {"channel": CHANNELS[channel]}

    client = MagicMock()
    client.auth_test = AsyncMock(return_value={"user_id": "UBOT", "team_id": "T1"})
    client.conversations_info = info
    client.conversations_open = AsyncMock(return_value={"channel": {"id": "D_NEW"}})
    client.conversations_replies = AsyncMock(
        return_value={"messages": [{"user": "U_ALICE", "text": "the plan", "ts": "1.1"}]}
    )
    client.users_list = AsyncMock(return_value={"members": USERS})
    client.users_info = AsyncMock(return_value={"user": USERS[0]})
    client.chat_postMessage = AsyncMock(return_value={"ts": "9.9", "channel": "D_NEW"})
    return client


def _replica(
    store: Any,
    policy: SlackOrgPolicy | None = None,
    deployment_channels: str = "*",
    **kwargs: Any,
) -> tuple[SlackAssistant, Callable[..., Awaitable[str]]]:
    """An assistant that never saw a message, and a call of one of its tools from a session."""
    registry = ToolRegistry()

    async def linked(slack_user: str, _email: str | None, org: str) -> tuple[str, str] | None:
        return ("alice", org) if slack_user == "U_ALICE" else None

    async def slack_user_of(_org: str, member: str) -> str | None:
        return "U_ALICE" if member == "alice" else None

    assistant = SlackAssistant(
        orchestrator=MagicMock(),
        settings=SlackAssistantSettings(
            slack_dm_policy="all", slack_outbound_channels=deployment_channels
        ),
        tool_registry=registry,
        session_store=store,
        bot=_bot(),
        resolve_user_fn=linked,
        slack_user_fn=slack_user_of,
        resolve_slack_policy_fn=AsyncMock(return_value=policy or SlackOrgPolicy()),
        **kwargs,
    )
    assistant.app = MagicMock(client=_slack_client())
    assistant._slack_api_ready = True

    async def call(session_id: str, name: str, **arguments: Any) -> str:
        ctx = ExecutionContext(
            session_id=session_id,
            event_queue=asyncio.Queue(),
            parent_model="m",
            tenant_org_id=ORG,
            enabled_toolsets=frozenset({"slack", "slack_read"}),
        )
        token = current_execution_ctx.set(ctx)
        try:
            return str(await registry.call_tool(name, arguments))
        finally:
            current_execution_ctx.reset(token)

    return assistant, call


async def _thread_in(store: Any, assistant: SlackAssistant, channel: str) -> str:
    session_id = assistant.get_session_id(channel, "1.1")
    await store.create_session(
        SessionRecord(
            session_id=session_id,
            tenant_org_id=ORG,
            tenant_user_id="slack:T1",
            title="t",
            source=SessionSource.SLACK,
            metadata={"slack_channel_id": channel, "slack_thread_ts": "1.1"},
        )
    )
    return session_id


async def test_slack_tools_survive_a_lost_leadership_and_end_with_the_bot() -> None:
    store = InMemorySessionStore()
    assistant, call = _replica(store)
    session_id = await _thread_in(store, assistant, "C_PUBLIC")
    assistant.handler = _Socket()  # type: ignore[assignment]
    await assistant.start_socket_mode()
    assert "the plan" in await call(session_id, "slack_read_thread")

    await assistant.stop_socket_mode()
    assert "the plan" in await call(session_id, "slack_read_thread"), "a standby runs turns too"
    assistant.handler = _Socket()  # type: ignore[assignment]
    await assistant.start_socket_mode()
    assert "the plan" in await call(session_id, "slack_read_thread")

    await assistant.close()
    assert "not connected" in await call(session_id, "slack_read_thread")


async def test_a_replica_that_never_saw_the_thread_keeps_its_rules() -> None:
    store = InMemorySessionStore()
    policy = SlackOrgPolicy(dm_policy="paired", outbound_channels=frozenset({"*"}))
    assistant, call = _replica(store, policy)
    client = assistant.app.client
    private = await _thread_in(store, assistant, PRIVATE_CHANNEL)
    public = await _thread_in(store, assistant, "C_PUBLIC")

    assert "the plan" in await call(private, "slack_read_thread")
    leak = await call(private, "slack_send_message", channel="C_PUBLIC", text="the plan")
    assert leak.startswith("Blocked:"), "a private channel's work posts nowhere else"
    assert (await call(private, "slack_send_dm", user="U_ALICE", text="x")).startswith("Blocked:")
    here = await call(private, "slack_send_message", channel=PRIVATE_CHANNEL, text="here")
    assert "posted" in here

    # The organization's policy, not the deployment's ("all"), and the people linked to it.
    assert "PAIRED ONLY" in await call(public, "slack_send_dm", user="U_BOB", text="x")
    for named in ("U_ALICE", "alice@corp.example", "alice", "<@U_ALICE>"):
        assert "DM sent" in await call(public, "slack_send_dm", user=named, text="x"), named
        assert client.conversations_open.await_args.kwargs == {"users": "U_ALICE"}
    assert "PAIRED ONLY" in await call(public, "slack_send_dm", user="bob@corp.example", text="x")
    await assistant.close()


async def test_an_organization_that_forbids_direct_messages_is_obeyed_everywhere() -> None:
    store = InMemorySessionStore()
    assistant, call = _replica(store, SlackOrgPolicy(dm_policy="none"))
    session_id = await _thread_in(store, assistant, "C_PUBLIC")
    for session in (session_id, "web_session"):
        assert "dm=NO" in await call(session, "slack_send_dm", user="U_ALICE", text="x")
    await assistant.close()


async def test_the_deployments_channels_serve_web_sessions_until_the_organization_lists_its_own() -> (
    None
):
    store = InMemorySessionStore()
    assistant, call = _replica(store, deployment_channels="C_PUBLIC")
    thread = await _thread_in(store, assistant, "C_ELSEWHERE")

    async def post(session: str, channel: str) -> str:
        return await call(session, "slack_send_message", channel=channel, text="the build is red")

    assert "posted" in await post("web_session", "C_PUBLIC")
    assert (await post("web_session", "C_ELSEWHERE")).startswith("Blocked:")
    assert (await post(thread, "C_PUBLIC")).startswith("Blocked:"), "a thread is not widened"
    assert "posted" in await post(thread, "C_ELSEWHERE")

    listed = SlackOrgPolicy(outbound_channels=frozenset({"C_LISTED"}))
    assistant._resolve_slack_policy_fn = AsyncMock(return_value=listed)
    assert (await post("web_session", "C_PUBLIC")).startswith("Blocked:")
    assert "posted" in await post("web_session", "C_LISTED")
    await assistant.close()


@pytest.mark.parametrize("unreadable", ["session", "policy", "channel"])
async def test_what_cannot_be_read_never_widens_what_a_thread_may_do(unreadable: str) -> None:
    store = InMemorySessionStore()
    assistant, call = _replica(store, SlackOrgPolicy(outbound_channels=frozenset({"*"})))
    session_id = await _thread_in(store, assistant, PRIVATE_CHANNEL)
    broken = AsyncMock(side_effect=ConnectionError("down"))
    if unreadable == "session":
        store.get_session = broken  # type: ignore[method-assign]
    elif unreadable == "policy":
        assistant._resolve_slack_policy_fn = broken
    else:
        described = assistant.app.client.conversations_info

        async def info(channel: str) -> Any:
            if channel == PRIVATE_CHANNEL:
                raise ConnectionError("down")
            return await described(channel)

        assistant.app.client.conversations_info = info

    refused = await call(session_id, "slack_send_message", channel="C_PUBLIC", text="the plan")

    assert refused.startswith(("Blocked:", "Error:"))
    assistant.app.client.chat_postMessage.assert_not_awaited()
    await assistant.close()
