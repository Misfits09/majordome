"""A person's turn limit holds however they ask for a turn."""

from __future__ import annotations

from typing import Any

import pytest
from api.main import app
from api.services.audit import GovernanceRateLimiter
from api.turns import shared
from fastapi.testclient import TestClient

from tests.support.real_app import Tenant, client, tenant

__all__ = ["client", "tenant"]


def _until_answer(socket: Any, message_id: str) -> dict[str, Any]:
    while True:
        frame: dict[str, Any] = socket.receive_json()
        if frame.get("message_id") == message_id and frame.get("type") in ("ack", "error"):
            return frame


def test_every_way_to_ask_for_a_turn_is_refused_past_the_limit(
    client: TestClient, tenant: Tenant, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The store is kept on the application and may hold the pool of an earlier test's run.
    monkeypatch.setattr(app.state, "template_store", None, raising=False)
    template = client.post(
        "/v1/templates",
        json={"name": "Daily", "prompt": "Say hello", "permission_mode": "auto"},
        headers=tenant.owner,
    )
    assert template.status_code in (200, 201), template.text
    existing = tenant.session(client)
    monkeypatch.setattr(shared, "_api_rate_limiter", GovernanceRateLimiter(per_user_per_minute=2))
    for _ in range(2):
        tenant.session(client, initial_prompt="hello")
    before = len(client.get("/v1/sessions", headers=tenant.owner).json())

    refused = {
        "creation": client.post(
            "/v1/sessions", json={"initial_prompt": "hello"}, headers=tenant.owner
        ),
        "template": client.post(
            f"/v1/templates/{template.json()['id']}/start", headers=tenant.owner
        ),
        "rest": client.post(
            f"/v1/sessions/{existing}/turns", json={"prompt": "hello"}, headers=tenant.owner
        ),
    }
    with client.websocket_connect(f"/v1/sessions/{existing}/ws", headers=tenant.owner) as socket:
        socket.send_json({"type": "turn", "content": "hello", "message_id": "msg_limited"})
        answer = _until_answer(socket, "msg_limited")

    assert {way: r.status_code for way, r in refused.items()} == dict.fromkeys(refused, 429)
    assert (answer["type"], answer["code"]) == ("error", "rate_limited"), answer
    assert "Rate limit exceeded" in answer["detail"]
    # A refused creation leaves nothing behind, and a session without a prompt is not a turn.
    assert len(client.get("/v1/sessions", headers=tenant.owner).json()) == before
    tenant.session(client)
    # Somebody else has their own allowance.
    theirs = client.post("/v1/sessions", json={"initial_prompt": "hello"}, headers=tenant.colleague)
    assert theirs.status_code == 200, theirs.text


def test_a_message_sent_again_past_the_limit_hears_that_it_was_taken(
    client: TestClient, tenant: Tenant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A page that never heard the first answer asks again: told "refused", it would call a turn
    that runs a failure, and drop its session."""
    session = tenant.session(client)
    monkeypatch.setattr(shared, "_api_rate_limiter", GovernanceRateLimiter(per_user_per_minute=1))
    turn = {"prompt": "hello", "message_id": f"msg_unheard_{tenant.org}"}

    def ask(**body: str) -> Any:
        return client.post(f"/v1/sessions/{session}/turns", json=body, headers=tenant.owner)

    assert ask(**turn).json()["status"] == "started"
    assert ask(prompt="another").status_code == 429
    again = ask(**turn)
    assert (again.status_code, again.json().get("status")) == (200, "duplicate"), again.text
    client.delete(f"/v1/sessions/{session}", headers=tenant.owner)
