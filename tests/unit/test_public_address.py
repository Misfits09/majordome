"""Every channel links to the web app's address, however the deployment names it."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from api.bootstrap.chat import _Callbacks
from api.main import app
from api.services.slack_bots import SlackIdentity
from fastapi.testclient import TestClient
from slack_assistant.config import SlackAssistantSettings

ADDRESS = "https://agents.example.test"


@pytest.fixture(autouse=True)
def only_the_older_name(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("MAJORDOME_PUBLIC_URL", "APP_URL", "FRONTEND_URL"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("NEXTAUTH_URL", f"{ADDRESS}/")


def test_slack_and_chat_threads_link_to_it() -> None:
    assert SlackAssistantSettings().slack_web_base_url.rstrip("/") == ADDRESS
    host = _Callbacks.__new__(_Callbacks)
    host._core, host.org_id = MagicMock(), "default_org"
    assert host.bridge_callbacks().web_base_url == ADDRESS


def test_the_slack_manifest_returns_to_it_not_to_the_servers_own_address() -> None:
    headers = {
        "X-Tenant-Org-Id": "test_org",
        "X-Tenant-User-Id": "test_admin",
        "X-User-Role": "admin",
    }
    identity = SlackIdentity(team_id="T1", team_name="T", bot_user_id="U1", app_id="A1", handle="b")
    with (
        TestClient(app, headers=headers) as client,
        patch("api.routers.slack_bots._apply_to_running_bots", AsyncMock()),
        patch("api.routers.slack_bots.check_tokens", AsyncMock(return_value=identity)),
    ):
        created = client.post(
            "/v1/admin/slack/bots",
            json={
                "name": "Public address",
                "bot_token": "xoxb-invented",
                "app_token": "xapp-invented",
            },
        )
        assert created.status_code == 201, created.text
        manifest = client.get(f"/v1/admin/slack/bots/{created.json()['id']}/manifest").json()
    assert manifest["oauth_config"]["redirect_urls"] == [f"{ADDRESS}/v1/slack/connect/callback"]
