"""A Slack bot that cannot connect is reported and tried again, and stops no other bot."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from api.bootstrap import slack as slack_bootstrap
from api.bootstrap.slack import SlackBotManager, SlackRuntime
from api.services.slack_bot_status import UNREADABLE_TOKENS
from api.services.slack_bots import SlackBotRecord, SlackBotStore, SlackTokens
from slack_assistant.assistant import SlackAssistant
from slack_assistant.bot import SlackBot
from slack_assistant.config import SlackAssistantSettings
from slack_sdk.errors import SlackApiError
from slack_sdk.socket_mode.async_client import AsyncBaseSocketModeClient


class _Client(AsyncBaseSocketModeClient):
    """Slack's side of Socket Mode: refuses the app token as many times as it is told to."""

    refusals = 0
    asked = 0

    def __init__(self) -> None:
        self.up = False

    async def issue_new_wss_url(self) -> str:
        type(self).asked += 1
        if type(self).refusals > 0:
            type(self).refusals -= 1
            raise SlackApiError("refused", {"ok": False, "error": "invalid_auth"})
        return "wss://slack.test/link"

    async def is_connected(self) -> bool:
        return self.up


class _Handler:
    def __init__(self, **_: Any) -> None:
        self.client = _Client()

    async def start_async(self) -> None:
        self.client.up = True
        await asyncio.Event().wait()

    async def close_async(self) -> None:
        self.client.up = False


@pytest.fixture
async def manager(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[SlackBotManager]:
    _Client.refusals = _Client.asked = 0
    monkeypatch.setattr("slack_assistant.assistant.AsyncSocketModeHandler", _Handler)
    monkeypatch.setattr(slack_bootstrap, "STATUS_CHECK_SECONDS", 0.01)
    monkeypatch.setattr(slack_bootstrap, "FIRST_RETRY_SECONDS", 0.02)

    def build(_app: Any, _core: Any, _settings: Any, *, bot: SlackBot, **_: Any) -> SlackAssistant:
        assistant = SlackAssistant(
            orchestrator=MagicMock(), settings=SlackAssistantSettings(), bot=bot
        )
        assistant.app.client.auth_test = AsyncMock(
            return_value={"user_id": "UBOT", "team_id": "T1", "team": "Corp"}
        )
        return assistant

    monkeypatch.setattr(slack_bootstrap, "_build_assistant", build)
    core = SimpleNamespace(cluster_dsn=None, db_manager=None)
    made = SlackBotManager(
        SimpleNamespace(state=SimpleNamespace()),  # type: ignore[arg-type]
        core,  # type: ignore[arg-type]
        SlackBotStore(None),
    )
    yield made
    await made.stop()


async def _add(manager: SlackBotManager, org: str) -> str:
    record = SlackBotRecord(id="", org_id=org, name=f"Bot of {org}")
    tokens = SlackTokens("xoxb-not-a-token", "xapp-not-a-token")
    return (await manager._bot_store.create(record, tokens)).id


async def _state(manager: SlackBotManager, org: str) -> tuple[str, str]:
    statuses = await manager._bot_store.statuses(org)
    latest = next(iter(statuses.values()), None) or {}
    return str(latest.get("state") or ""), str(latest.get("error") or "")


async def _until(condition: Callable[[], Any]) -> None:
    async with asyncio.timeout(5):
        while not await condition():  # noqa: ASYNC110 - an arbitrary predicate
            await asyncio.sleep(0.01)


async def test_a_refused_token_is_said_and_the_bot_connects_once_it_is_accepted(
    manager: SlackBotManager,
) -> None:
    _Client.refusals = 3
    await _add(manager, "org_a")
    await manager.sync()

    async def refused() -> bool:
        return await _state(manager, "org_a") == (
            "error",
            "Slack refused the app-level token: invalid_auth",
        )

    async def connected() -> bool:
        return await _state(manager, "org_a") == ("connected", "")

    await _until(refused)
    await _until(connected)
    assert _Client.asked == 4, "each try asks once"


async def test_a_bot_whose_tokens_do_not_open_stops_no_other_organizations_bot(
    manager: SlackBotManager,
) -> None:
    store = manager._bot_store
    first, broken, last = [await _add(manager, org) for org in ("org_a", "org_b", "org_c")]
    record, _, app_token = store._memory[broken]
    store._memory[broken] = (record, "not-sealed-by-this-key", app_token)

    await manager.sync()

    assert set(manager._runtimes) == {first, last}
    assert await _state(manager, "org_b") == ("error", UNREADABLE_TOKENS)


async def test_a_running_bot_outlives_tokens_that_no_longer_open(manager: SlackBotManager) -> None:
    store = manager._bot_store
    bot = await _add(manager, "org_a")
    await manager.sync()
    runtime = manager._runtimes[bot]
    record, _, app_token = store._memory[bot]
    store._memory[bot] = (record, "sealed-by-the-next-key", app_token)

    await manager.sync()

    assert manager._runtimes[bot] is runtime


async def test_a_listener_that_ended_is_started_again_at_the_next_sync(
    manager: SlackBotManager,
) -> None:
    bot = await _add(manager, "org_a")
    await manager.sync()
    dead: SlackRuntime = manager._runtimes[bot]
    dead.task.cancel()
    await asyncio.gather(dead.task, return_exceptions=True)

    await manager.sync()

    assert manager._runtimes[bot] is not dead
