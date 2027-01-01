"""The ticket that started a session hears how it went, with a way to the whole of it."""

from __future__ import annotations

import json
import os
import uuid
from typing import Any

import httpx
import pytest
from api.db.models import OrganizationModel
from api.db.session import DatabaseSessionManager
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


@pytest.mark.parametrize("source", ["jira_issue", "linear_issue"])
async def test_only_the_named_organization_comments_with_the_deployments_credentials(
    tracker: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch, source: str
) -> None:
    ours, theirs = f"named_{source}", f"other_{source}"
    monkeypatch.setenv("TRACKER_TOKENS_ORG_ID", ours)
    metadata = {"trigger_source": source, "ticket_key": "ACME-1"}

    await run_turn(theirs, metadata=metadata, final_text="Not theirs to say.")
    assert tracker == []
    await run_turn(ours, metadata=metadata, final_text="Fixed it.")

    assert tracker and "Not theirs" not in json.dumps(tracker)


async def test_with_several_organizations_nothing_is_commented_until_one_is_named(
    tracker: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    if not os.getenv("ADMIN_DATABASE_URL"):
        pytest.skip("TEST/ADMIN_DATABASE_URL not configured")
    monkeypatch.delenv("TRACKER_TOKENS_ORG_ID", raising=False)
    orgs = [f"org_{uuid.uuid4().hex[:8]}" for _ in range(2)]
    admin = DatabaseSessionManager(os.environ["ADMIN_DATABASE_URL"])
    async with admin.session() as session:
        for org in orgs:
            session.add(OrganizationModel(id=org, name=org, slug=org.replace("_", "-")))
    await admin.close()
    db = DatabaseSessionManager(os.environ["TEST_DATABASE_URL"])
    metadata = {"trigger_source": "jira_issue", "ticket_key": "ACME-1"}

    assert not await ticket_trackers.post_outcome(orgs[0], db, metadata, "Done.")
    assert tracker == []
    monkeypatch.setenv("TRACKER_TOKENS_ORG_ID", orgs[0])
    assert await ticket_trackers.post_outcome(orgs[0], db, metadata, "Done.")
    await db.close()
