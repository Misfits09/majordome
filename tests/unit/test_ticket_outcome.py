"""The ticket that started a session hears how it went, with a way to the whole of it."""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest
from api.services import ticket_trackers

from tests.turn_harness import run_turn

ADDRESS = "https://agents.example.test"


@pytest.fixture
def tracker(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """Jira and Linear, faked: what they were sent."""
    sent: list[dict[str, Any]] = []

    def answer(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        sent.append(body)
        if "query" in body and "issue(" in body["query"]:
            return httpx.Response(200, json={"data": {"issue": {"id": "lin-1"}}})
        return httpx.Response(201, json={"data": {"commentCreate": {"success": True}}})

    real = httpx.AsyncClient

    def client(**kwargs: Any) -> httpx.AsyncClient:
        return real(transport=httpx.MockTransport(answer), **kwargs)

    monkeypatch.setattr(ticket_trackers.httpx, "AsyncClient", client)
    monkeypatch.setenv("MAJORDOME_PUBLIC_URL", ADDRESS)
    monkeypatch.setenv("JIRA_BASE_URL", "https://jira.example.test")
    monkeypatch.setenv("JIRA_EMAIL", "bot@example.test")
    monkeypatch.setenv("JIRA_API_TOKEN", "invented-jira-token")
    monkeypatch.setenv("LINEAR_API_KEY", "invented-linear-key")
    return sent


@pytest.mark.parametrize("source", ["jira_issue", "linear_issue"])
async def test_the_comment_ends_with_the_address_of_the_session(
    tracker: list[dict[str, Any]], source: str
) -> None:
    org = f"ticket_{source}"

    await run_turn(
        org, metadata={"trigger_source": source, "ticket_key": "ACME-1"}, final_text="Fixed it."
    )

    link = f"{ADDRESS}/chat/session_{org}"
    if source == "jira_issue":
        summary, address = tracker[-1]["body"]["content"]
        assert summary["content"][0]["text"] == "Fixed it."
        assert address["content"][0]["marks"] == [{"type": "link", "attrs": {"href": link}}]
    else:
        assert tracker[-1]["variables"]["body"] == f"Fixed it.\n\n{link}"
