"""``/v1/slack/status`` says how each bot is doing, whichever replica answers."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Iterator
from dataclasses import asdict
from typing import Any

import pytest
from api.auth.session_manager import SESSION_COOKIE_NAME, create_session_token
from api.main import app
from api.services.slack_bot_status import STALE_SECONDS, SlackBotStatus
from api.services.slack_bots import SlackBotRecord, SlackBotStore, SlackTokens
from fastapi.testclient import TestClient

ORG = "org_slack_status"
TOKENS = SlackTokens("xoxb-not-a-token", "xapp-not-a-token")


@pytest.fixture
def store() -> Iterator[SlackBotStore]:
    kept, app.state.slack_bot_store = (
        getattr(app.state, "slack_bot_store", None),
        SlackBotStore(None),
    )
    yield app.state.slack_bot_store
    app.state.slack_bot_store = kept


def _status(role: str = "admin", org: str = ORG) -> dict[str, Any]:
    client = TestClient(app)
    token = create_session_token(user_id="u1", org_id=org, roles=[role])
    client.cookies.set(SESSION_COOKIE_NAME, token)
    response = client.get("/v1/slack/status")
    assert response.status_code == 200
    data: dict[str, Any] = response.json()
    return data


def _bot(store: SlackBotStore, name: str, report: SlackBotStatus | None, **fields: Any) -> str:
    async def make() -> str:
        record = SlackBotRecord(id="", org_id=ORG, name=name, **fields)
        bot = await store.create(record, TOKENS)
        if report is not None:
            await store.save_status(ORG, bot.id, asdict(report))
        return bot.id

    return asyncio.run(make())


def test_each_bot_has_its_own_state_and_nothing_is_invented(store: SlackBotStore) -> None:
    now = int(time.time())
    _bot(store, "Up", SlackBotStatus("connected", "", now, {"turns_admitted": 7}))
    _bot(store, "Refused", SlackBotStatus("error", "Slack refused it: invalid_auth", now - 9000))
    _bot(store, "Gone", SlackBotStatus("connected", "", int(now - STALE_SECONDS - 1)))
    _bot(store, "Never", None)
    _bot(store, "Off", SlackBotStatus("connected", "", now), enabled=False)

    data = _status()

    states = {bot["name"]: bot["state"] for bot in data["bots"]}
    assert states == {
        "Up": "connected",
        "Refused": "error",
        "Gone": "offline",
        "Never": "offline",
        "Off": "disabled",
    }
    by_name = {bot["name"]: bot for bot in data["bots"]}
    assert "invalid_auth" in by_name["Refused"]["error"]
    assert by_name["Up"]["quota_counters"] == {"turns_admitted": 7}
    assert by_name["Up"]["bot_user_id"] is None, "an unknown id is not made up"
    assert data["is_connected"] is False and data["status_message"].startswith("1 of 4")

    member = _status(role="developer")
    assert {bot["error"] for bot in member["bots"]} == {""}, "why is for administrators"
    assert _status(org="org_other")["bots"] == []


def test_slack_test_connection_without_tokens_returns_graceful_response() -> None:
    data = TestClient(app).post("/v1/slack/test").json()
    assert data["success"] is False and data["ok"] is False
