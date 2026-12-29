"""The organization's chat settings, each changed through the real application and then seen in
what a Teams message does."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from typing import Any

import pytest
from api.main import app
from api.models import AgentPersonaModel
from api.services.agent_access import set_grants
from api.services.personas import delete_persona, save_persona
from api.turns.tasks import overlay_after_restart
from httpx import ASGITransport, AsyncClient

from tests.integration.test_teams_end_to_end import ORG, _link, _Teams, conversation

__all__ = ["conversation"]


@pytest.fixture
async def chat_settings() -> AsyncIterator[Any]:
    async def save(**config: Any) -> int:
        headers = {"X-Tenant-Org-Id": ORG, "X-Tenant-User-Id": "root", "X-User-Role": "admin"}
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.put(
                "/v1/admin/settings/chat",
                json={"config": config, "locked_keys": []},
                headers=headers,
            )
        return response.status_code

    yield save


async def _agent(name: str, *, guests: bool) -> str:
    agent = AgentPersonaModel(
        id=f"agent-chat-{name.lower()}",
        name=name,
        role_title="x",
        system_prompt=f"{name.upper()}-MARKER",
        model="",
        scope="org",
    )
    saved = await save_persona(None, ORG, "root", True, agent)
    if guests:
        await set_grants(None, ORG, saved.id, [("everyone", ""), ("guests", "")], "root")
    return str(saved.id)


async def _asked_again(side: _Teams, before: int) -> None:
    """The model is asked once more: the message started a turn."""
    for _ in range(200):
        if len(side.core.model.requests) > before:
            return
        await asyncio.sleep(0.01)
    raise AssertionError("no turn started")


@pytest.mark.setting("chat.agent")
async def test_the_chosen_agent_answers_in_chat_and_after_a_restart(
    conversation: _Teams, chat_settings: Any
) -> None:
    assert await chat_settings(agent="agent-nobody-made") == 422
    agent = await _agent("Triage", guests=True)
    assert await chat_settings(agent=agent) == 200
    await _link(conversation)
    await conversation.say("hello")
    await conversation.sees("Published it.")
    assert "TRIAGE-MARKER" in str(conversation.core.model.requests[0])

    (record,) = await conversation.core.session_store.list_sessions(ORG, "member-ada")
    stored = await conversation.core.session_store.get_session(record.session_id)
    assert stored is not None
    rebuilt = await overlay_after_restart(app.state, stored, "member-ada")
    assert rebuilt is not None and rebuilt.default_agent_id == agent


@pytest.mark.setting("chat.agent")
async def test_a_guest_cannot_use_a_chat_agent_that_guests_were_not_granted(
    conversation: _Teams, chat_settings: Any
) -> None:
    await chat_settings(agent=await _agent("Members", guests=False))
    await conversation.say("hello", chat="channel")
    await conversation.sees('You do not have access to the agent "Members"')
    assert conversation.core.model.requests == []


@pytest.mark.setting("chat.agent")
async def test_a_chat_agent_deleted_since_it_was_chosen_does_not_stop_the_bot(
    conversation: _Teams, chat_settings: Any
) -> None:
    agent = await _agent("Gone", guests=True)
    assert await chat_settings(agent=agent) == 200
    await delete_persona(None, ORG, "root", True, agent)
    await conversation.say("hello", chat="channel")
    await conversation.sees("Published it.")


@pytest.mark.setting("chat.allowed_channels")
async def test_the_bot_answers_only_in_the_listed_channels(
    conversation: _Teams, chat_settings: Any
) -> None:
    assert await chat_settings(allowed_channels=["conv-elsewhere"]) == 200
    await conversation.say("hello", chat="channel")
    await conversation.sees("not enabled in this conversation")
    await conversation.sees("`conv-channel`")
    assert conversation.core.model.requests == []
    # A direct chat is not a channel.
    await conversation.say("hello")
    await conversation.sees("Published it.")

    assert await chat_settings(allowed_channels=["conv-channel"]) == 200
    asked = len(conversation.core.model.requests)
    await conversation.say("hello", chat="channel")
    await _asked_again(conversation, asked)


@pytest.mark.setting("chat.allow_guests")
async def test_guests_can_be_turned_off(conversation: _Teams, chat_settings: Any) -> None:
    await conversation.say("ship it", chat="channel")
    await conversation.sees("Published it.")
    assert await chat_settings(allow_guests=False) == 200
    asked = len(conversation.core.model.requests)
    await conversation.say("ship it again", chat="channel", user="mallory")
    await conversation.sees("only work for linked members")
    assert len(conversation.core.model.requests) == asked
    await _link(conversation)
    await conversation.say("ship it", chat="channel")
    await _asked_again(conversation, asked)
