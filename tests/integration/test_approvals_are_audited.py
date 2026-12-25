"""Whoever says yes or no to the agent, and wherever, is in the audit trail."""

from __future__ import annotations

import time
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from api.main import app
from api.services.audit import AuditService
from api.store import InMemorySessionStore
from api.turns.gates import answer_approval
from fastapi.testclient import TestClient

from specifications.interfaces.events import EventType, SessionEvent

HEADERS = {"X-Tenant-Org": "org_audited", "X-Tenant-User": "ada", "X-User-Roles": "member"}


@pytest.fixture
def recorded(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    seen: list[dict[str, Any]] = []

    async def record(_self: Any, **fields: Any) -> None:
        seen.append(fields)

    monkeypatch.setattr(AuditService, "record_approval_decision", record)
    return seen


def test_an_approval_clicked_in_the_cockpit_is_audited(
    recorded: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The cockpit answers over its socket, which recorded nothing: only the REST route did."""
    with TestClient(app) as client:
        session_id = client.post("/v1/sessions", json={"title": "a"}, headers=HEADERS).json()[
            "session_id"
        ]
        state: Any = client.app.state  # type: ignore[attr-defined]
        monkeypatch.setattr(state.orchestrator, "submit_human_approval", AsyncMock())
        asked = {
            "action_id": "a1",
            "action_type": "git_push",
            "risk_level": "high",
            "command_or_path": "git push",
        }
        with client.websocket_connect(f"/v1/sessions/{session_id}/ws", headers=HEADERS) as socket:
            socket.receive_json()
            client.portal.call(  # type: ignore[union-attr]
                state.event_bus.publish,
                SessionEvent(session_id, EventType.APPROVAL_REQUIRED, asked),
            )
            socket.send_json({"type": "approval", "action_id": "a1", "approved": True})
            deadline = time.monotonic() + 5
            while not recorded and time.monotonic() < deadline:
                time.sleep(0.02)

    assert [
        (r["session_id"], r["action_type"], r["risk_level"], r["approved"], r["approved_by"])
        for r in recorded
    ] == [(session_id, "git_push", "high", True, "dev_user")]


async def test_an_approval_nothing_waits_for_records_nothing(
    recorded: list[dict[str, Any]],
) -> None:
    gone = SimpleNamespace(submit_human_approval=AsyncMock(side_effect=KeyError("a1")))

    with pytest.raises(KeyError):
        await answer_approval(
            orchestrator=gone,
            session_store=InMemorySessionStore(),
            event_bus=None,
            db_mgr=None,
            org_id="o",
            session_id="s",
            action_id="a1",
            approved=True,
            decided_by="ada",
        )

    assert recorded == []
