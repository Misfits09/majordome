"""Two administrators saving from the same page keep both changes, and the audit says what
changed. Driven through the application."""

from typing import Any

import pytest
from api.main import app
from api.services.audit import AuditService
from api.services.settings import merged_locks
from fastapi.testclient import TestClient


def test_two_saves_from_the_same_page_keep_both_changes(monkeypatch: pytest.MonkeyPatch) -> None:
    audited: list[dict[str, Any]] = []

    write = AuditService.record

    async def record(self: Any, action: str, **entry: Any) -> Any:
        audited.append(entry.get("metadata") or {})
        return await write(self, action, **entry)

    monkeypatch.setattr(AuditService, "record", record)
    with TestClient(app) as client:
        url = "/v1/admin/settings/models"
        client.put(url, json={"config": {}, "locked_keys": []})
        shown = client.get(url).json()
        base: dict[str, Any] = {"zero_retention": False, "fast_model": ""}

        def save(changes: dict[str, Any]) -> dict[str, Any]:
            response = client.put(
                url,
                json={
                    "config": {**base, **changes},
                    "locked_keys": shown["locked_keys"],
                    "base_config": base,
                    "base_locked_keys": shown["locked_keys"],
                },
            )
            assert response.status_code == 200, response.text
            return response.json()

        try:
            save({"zero_retention": True})
            saved = save({"fast_model": "openrouter/openai/gpt-6-luna"})
            assert saved["config"]["zero_retention"] is True
            assert saved["config"]["fast_model"] == "openrouter/openai/gpt-6-luna"
            assert audited[1]["changes"] == {"zero_retention": [None, True]}, audited
        finally:
            client.put(url, json={"config": {}, "locked_keys": []})


def test_a_model_the_rules_exclude_is_refused_at_the_save() -> None:
    with TestClient(app) as client:
        refused = client.put(
            "/v1/admin/settings/models",
            json={
                "config": {
                    "provider_allowlist": ["openrouter"],
                    "fallback_models": ["openai/gpt-6-luna"],
                },
                "locked_keys": [],
            },
        )
        assert refused.status_code == 422 and "not permitted" in refused.text
        role = {
            "id": "scout",
            "name": "Scout",
            "role_title": "Scout",
            "description": "Looks around",
            "system_prompt": "Look around.",
            "model": "deepseek/deepseek-v4-pro",
        }
        try:
            client.put(
                "/v1/admin/settings/models",
                json={"config": {"provider_allowlist": ["openrouter"]}, "locked_keys": []},
            )
            saved = client.put("/v1/subagents/scout", json=role)
            assert saved.status_code == 422 and "not permitted" in saved.text
        finally:
            client.put("/v1/admin/settings/models", json={"config": {}, "locked_keys": []})


def test_a_lock_someone_else_added_survives_a_save() -> None:
    assert merged_locks(["a", "b"], ["c"], ["a"]) == ["b", "c"]


def test_saving_one_key_leaves_the_others_following_the_default_and_it_can_go_back() -> None:
    url = "/v1/admin/settings/user_preferences"

    def source(client: TestClient, key: str) -> str:
        return str(client.get(url).json()["provenance"][key]["source"])

    with TestClient(app) as client:
        shown = client.get(url).json()["config"]
        # As the settings form saves: only what changed, with what it showed for it.
        saved = client.put(
            url,
            json={
                "config": {"git_branch_prefix": "team/"},
                "base_config": {"git_branch_prefix": shown["git_branch_prefix"]},
            },
        )
        assert saved.status_code == 200, saved.text
        assert source(client, "git_branch_prefix") == "org"
        assert source(client, "permission_mode") == "platform"

        # "Back to default": in the base and not in the config.
        client.put(url, json={"config": {}, "base_config": {"git_branch_prefix": "team/"}})
        assert source(client, "git_branch_prefix") == "platform"
        assert client.get(url).json()["config"] == shown
