"""The cockpit is told when no provider key exists, so the first message is not how a person
finds out; it stays quiet whenever a model may answer."""

import pytest
from api.main import app
from fastapi.testclient import TestClient

KEY_VARIABLES = (
    "ANTHROPIC_API_KEY",
    "OPENROUTER_API_KEY",
    "OPENAI_API_KEY",
    "GEMINI_API_KEY",
    "GOOGLE_API_KEY",
    "DEEPSEEK_API_KEY",
    "MAJORDOME_MODEL_STUB",
    "MAJORDOME_DEFAULT_MODEL",
)


def _who(user: str, role: str, org: str) -> dict[str, str]:
    return {"X-Tenant-Org-Id": org, "X-Tenant-User-Id": user, "X-User-Role": role}


def test_a_key_anywhere_it_can_come_from_silences_the_notice(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for name in KEY_VARIABLES:
        monkeypatch.delenv(name, raising=False)
    org = "org_model_access"
    with TestClient(app) as client:

        def available(user: str, role: str = "member") -> bool:
            answered = client.get("/v1/me/model-access", headers=_who(user, role, org))
            assert answered.status_code == 200, answered.text
            return bool(answered.json()["available"])

        assert not available("ada")
        assert not available("ada", "viewer")
        assert not available("root", "admin")

        stored = client.post(
            "/v1/user/credentials",
            headers=_who("ada", "member", org),
            json={"provider": "anthropic", "api_key": "not-a-real-key-000000", "label": "mine"},
        )
        assert stored.status_code in (200, 201), stored.text
        assert available("ada")
        # A member's own key answers nobody else's messages.
        assert not available("bob")

        monkeypatch.setenv("OPENAI_API_KEY", "not-a-real-key-111111")
        assert available("bob")
        monkeypatch.delenv("OPENAI_API_KEY")
        monkeypatch.setenv("MAJORDOME_DEFAULT_MODEL", "ollama/llama3.1")
        assert available("bob")


@pytest.mark.parametrize("domain, key", [("models", "default_model"), ("user", "preferred_model")])
def test_a_chosen_model_that_needs_no_key_silences_the_notice(
    domain: str, key: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name in KEY_VARIABLES:
        monkeypatch.delenv(name, raising=False)
    org = f"org_model_access_{key}"
    admin = _who("root", "admin", org)
    with TestClient(app) as client:

        def available() -> bool:
            return bool(client.get("/v1/me/model-access", headers=admin).json()["available"])

        assert not available()
        url, body = (
            ("/v1/admin/settings/models", {"config": {key: "ollama/llama3"}})
            if domain == "models"
            else ("/v1/settings/user_preferences", {"overrides": {key: "ollama/llama3"}})
        )
        saved = client.put(url, headers=admin, json=body)
        assert saved.status_code == 200, saved.text
        assert available()


def test_the_check_needs_a_signed_in_caller(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DEV_AUTH_BYPASS", "false")
    with TestClient(app) as client:
        assert client.get("/v1/me/model-access").status_code == 401
