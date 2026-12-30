"""Every change a person makes to what the organization holds leaves a record without its values."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator, Iterator
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest
from api.main import app
from api.routers import mcp_servers, slack_bots
from api.services.audit import AuditEvent, AuditService
from api.services.audit_trail import AUDITED, NOT_AUDITED
from api.services.slack_bots import SlackIdentity
from fastapi.testclient import TestClient

from tests.support.real_app import Tenant, client, database, tenant

__all__ = ["client", "tenant"]

CHANGING = {"POST", "PUT", "PATCH", "DELETE"}


def _routes(routes: list[Any]) -> Iterator[Any]:
    for route in routes:
        included = getattr(route, "original_router", None)
        if included is not None:
            yield from _routes(included.routes)
        else:
            yield route


def test_every_route_that_changes_something_is_audited_or_says_why_not() -> None:
    served = {
        (method, route.path)
        for route in _routes(app.routes)
        for method in (getattr(route, "methods", None) or set()) & CHANGING
    }
    classified = set(AUDITED) | set(NOT_AUDITED)

    assert served - classified == set(), "add them to AUDITED or NOT_AUDITED"
    assert classified - served == set(), "no such route"
    assert not set(AUDITED) & set(NOT_AUDITED)


class Trail:
    """What was recorded, one call at a time."""

    def __init__(self) -> None:
        self.events: list[AuditEvent] = []
        self._read = 0

    def after(self, answer: httpx.Response, *types: str) -> dict[str, Any]:
        """``answer`` succeeded and left exactly one record of each of ``types``."""
        assert answer.is_success, f"{answer.request.url}: {answer.text}"
        new, self._read = self.events[self._read :], len(self.events)
        said = f"{answer.request.method} {answer.request.url.path}"
        assert sorted(event.event_type for event in new) == sorted(types), said
        body = answer.json() if answer.content else {}
        return body if isinstance(body, dict) else {}


@pytest.fixture
def trail(tenant: Tenant, monkeypatch: pytest.MonkeyPatch) -> Trail:
    kept = Trail()
    record = AuditService.record

    async def keep(self: AuditService, event_type: str, **values: Any) -> AuditEvent:
        event = await record(self, event_type, **values)
        # A turn another test left in the database is resumed meanwhile, and records its own.
        if event.org_id == tenant.org:
            kept.events.append(event)
        return event

    monkeypatch.setattr(AuditService, "record", keep)
    return kept


SECRET_TEXT = "Invented instruction text nobody may copy"
SECRET_KEY = "sk-invented-audit-key-000000"


def test_changes_to_what_the_organization_holds_are_recorded(
    client: TestClient, tenant: Tenant, trail: Trail, monkeypatch: pytest.MonkeyPatch
) -> None:
    admin = tenant.admin

    # Sessions: sharing and ending one, not renaming it or working in it.
    session = f"/v1/sessions/{tenant.session(client)}"
    client.get("/v1/me/access", headers=tenant.colleague)
    trail.after(client.patch(session, json={"title": SECRET_TEXT}, headers=tenant.owner))
    shared = {"is_shared": True}
    trail.after(client.patch(session, json=shared, headers=tenant.owner), "session.shared")
    trail.after(
        client.post(f"{session}/share", json=shared, headers=tenant.owner), "session.shared"
    )
    trail.after(client.delete(session, headers=tenant.owner), "session.deleted")
    trail.after(
        client.post("/v1/sessions/cleanup", json={"idle_days": 1}, headers=admin), "session.deleted"
    )

    # Agents and roles.
    agent = {
        "id": f"reviewer-{tenant.org}",
        "name": "Reviewer",
        "role_title": "Reviewer",
        "description": "Reviews changes",
        "system_prompt": SECRET_TEXT,
        "scope": "org",
    }
    created = trail.after(client.post("/v1/agents", json=agent, headers=admin), "agent.saved")
    trail.after(client.delete(f"/v1/agents/{created['id']}", headers=admin), "agent.deleted")
    role = {**agent, "id": "audit-scout", "name": "Scout"}
    trail.after(
        client.put("/v1/subagents/audit-scout", json=role, headers=admin), "subagent_role.saved"
    )
    trail.after(client.delete("/v1/subagents/audit-scout", headers=admin), "subagent_role.deleted")

    # Skills, knowledge and templates.
    skill = {"name": "audit-logs", "body": SECRET_TEXT, "scope": "org"}
    made = trail.after(client.post("/v1/skills", json=skill, headers=admin), "skill.created")
    trail.after(client.delete(f"/v1/skills/{made['id']}", headers=admin), "skill.deleted")
    base = trail.after(
        client.post("/v1/knowledge/bases", json={"name": "Runbooks"}, headers=admin),
        "knowledge.changed",
    )
    base_id = base.get("id") or base["kb_id"]
    trail.after(client.delete(f"/v1/knowledge/bases/{base_id}", headers=admin), "knowledge.changed")
    template = {"name": "Nightly", "prompt": SECRET_TEXT, "scope": "org"}
    saved = trail.after(
        client.post("/v1/templates", json=template, headers=admin), "template.changed"
    )
    trail.after(client.delete(f"/v1/templates/{saved['id']}", headers=admin), "template.changed")

    # A mission, its secret and a run by hand.
    mission = {"name": "Triage", "instructions": SECRET_TEXT, "triggers": [{"source": "webhook"}]}
    body = trail.after(client.post("/v1/missions", json=mission, headers=admin), "mission.created")
    one = f"/v1/missions/{body['id']}"
    trail.after(client.patch(one, json={"enabled": False}, headers=admin), "mission.updated")
    trail.after(client.put(one, json=mission, headers=admin), "mission.updated")
    trail.after(client.post(f"{one}/secrets/inbound", headers=admin), "mission.secret_rotated")
    trail.after(client.delete(one, headers=admin), "mission.deleted")

    # Tool servers and repository setups. The server is never called.
    monkeypatch.setattr(mcp_servers, "_discover_oauth_settings", AsyncMock())
    monkeypatch.setattr(mcp_servers, "_tools_and_status", AsyncMock(return_value=([], "connected")))
    server = {"name": "Docs", "transport": "http", "endpoint_or_command": "https://93.184.215.14/m"}
    put = trail.after(
        client.post("/v1/mcp/servers", json=server, headers=admin), "mcp_server.added"
    )
    trail.after(client.delete(f"/v1/mcp/servers/{put['id']}", headers=admin), "mcp_server.removed")
    setup = {"repository": "acme/app", "command": "make setup"}
    kept = trail.after(
        client.post("/v1/repository-setups", json=setup, headers=admin), "repository_setup.changed"
    )
    trail.after(
        client.delete(f"/v1/repository-setups/{kept['id']}", headers=admin),
        "repository_setup.changed",
    )

    # Slack: a bot, its tokens and the workspace it serves.
    identity = SlackIdentity(
        team_id=f"T{tenant.org}",
        team_name="Invented",
        bot_user_id=f"U{tenant.org}",
        app_id=f"A{tenant.org}",
        handle="audit-bot",
    )
    monkeypatch.setattr(slack_bots, "check_tokens", AsyncMock(return_value=identity))
    monkeypatch.setattr(slack_bots, "_apply_to_running_bots", AsyncMock())
    tokens = {"bot_token": "xoxb-invented-audit", "app_token": "xapp-invented-audit"}
    bot = trail.after(
        client.post("/v1/admin/slack/bots", json={"name": "Audit", **tokens}, headers=admin),
        "slack_bot.created",
    )
    bot_url = f"/v1/admin/slack/bots/{bot['id']}"
    trail.after(client.put(bot_url, json=tokens, headers=admin), "slack_bot.updated")
    assert trail.events[-1].metadata["fields"] == ["app_token", "bot_token"]
    trail.after(client.put("/v1/admin/slack/workspace", headers=admin), "slack_workspace.bound")
    trail.after(
        client.delete("/v1/admin/slack/workspace", headers=admin), "slack_workspace.unbound"
    )
    trail.after(client.delete(bot_url, headers=admin), "slack_bot.deleted")

    # Teams and webhooks (their own records, once each).
    team = trail.after(
        client.post("/v1/teams", json={"name": "Audit"}, headers=admin), "team.created"
    )
    # The route's own record, which says more than the list's.
    assert trail.events[-1].metadata["name"] == "Audit"
    members = f"/v1/teams/{team['id']}/members/{tenant.user('colleague')}"
    trail.after(client.put(members, json={"role": "member"}, headers=admin), "team.member_changed")
    trail.after(client.delete(members, headers=admin), "team.member_changed")
    trail.after(
        client.patch(f"/v1/teams/{team['id']}", json={"name": "Audited"}, headers=admin),
        "team.updated",
    )
    trail.after(client.delete(f"/v1/teams/{team['id']}", headers=admin), "team.deleted")
    hook = {"url": "https://93.184.215.14/hooks", "events": ["turn.completed"]}
    added = trail.after(
        client.post("/v1/admin/webhooks", json=hook, headers=admin), "webhook.created"
    )
    hook_url = f"/v1/admin/webhooks/{(added.get('webhook') or added)['id']}"
    trail.after(client.patch(hook_url, json={"enabled": False}, headers=admin), "webhook.updated")
    trail.after(client.post(f"{hook_url}/secret", headers=admin), "webhook.secret_rotated")
    trail.after(client.delete(hook_url, headers=admin), "webhook.deleted")

    # Credentials, on another forge too, and a refused call records nothing.
    async def whoami(*_args: Any, **_kwargs: Any) -> str:
        return "audit-login"

    monkeypatch.setattr(app.state.git_engine.forges["gitlab"], "whoami", whoami)
    gitlab = "/v1/user/credentials/gitlab"
    trail.after(
        client.put(gitlab, json={"token": SECRET_KEY}, headers=tenant.owner), "credential_change"
    )
    trail.after(client.delete(gitlab, headers=tenant.owner), "credential_change")
    key = {"provider": "anthropic", "api_key": SECRET_KEY}
    trail.after(client.post("/v1/admin/credentials", json=key, headers=admin), "credential_change")
    assert client.post("/v1/teams", json={"name": "No"}, headers=tenant.owner).status_code == 403
    trail.after(client.get("/v1/teams", headers=admin))

    # Who, what and which fields; never a value.
    written = f"{trail.events}"
    assert SECRET_TEXT not in written and SECRET_KEY not in written
    assert "xoxb-invented-audit" not in written and "xapp-invented-audit" not in written
    renamed = next(e for e in trail.events if e.event_type == "mission.updated")
    assert renamed.actor_user_id == tenant.user("admin") and renamed.org_id == tenant.org
    assert renamed.metadata["mission_id"] == body["id"]
    assert renamed.metadata["fields"] == ["enabled"]
    if database() is not None:
        page = client.get("/v1/admin/audit?limit=200", headers=admin).json()
        assert {e["event_type"] for e in page["events"]} >= {"mission.created", "session.deleted"}


def _streamed(
    client: TestClient, method: str, path: str, body: dict[str, Any], headers: dict[str, str]
) -> httpx.Response:
    """A JSON body that arrives in pieces, as it does from a network."""
    raw = json.dumps(body).encode()

    async def pieces() -> AsyncIterator[bytes]:
        for start in range(0, len(raw), 64 * 1024):
            yield raw[start : start + 64 * 1024]

    async def send() -> httpx.Response:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as direct:
            return await direct.request(
                method,
                path,
                content=pieces(),
                headers={**headers, "content-type": "application/json"},
            )

    assert client.portal is not None
    answer: httpx.Response = client.portal.call(send)
    return answer


def test_a_large_request_cannot_share_a_session_unrecorded(
    client: TestClient, tenant: Tenant, trail: Trail
) -> None:
    session = f"/v1/sessions/{tenant.session(client)}"
    client.get("/v1/me/access", headers=tenant.colleague)
    trail.after(client.get(session, headers=tenant.owner))
    large = {"role": "user", "content": "x" * 700_000}
    padded = {"is_shared": True, "conversation_history": [large]}

    trail.after(_streamed(client, "PATCH", session, padded, tenant.owner), "session.shared")

    assert trail.events[-1].metadata["fields"] == ["conversation_history", "is_shared"]


def test_a_session_created_already_shared_is_recorded(
    client: TestClient, tenant: Tenant, trail: Trail
) -> None:
    colleague = tenant.user("colleague")
    client.get("/v1/me/access", headers=tenant.colleague)

    def create(**asked: Any) -> httpx.Response:
        body = {"title": SECRET_TEXT, **asked}
        return client.post("/v1/sessions", json=body, headers=tenant.owner)

    trail.after(create())
    trail.after(create(is_shared=False))
    for asked in ({"is_shared": True}, {"collaborators": [colleague]}):
        made = trail.after(create(**asked), "session.shared")
        assert trail.events[-1].session_id == made["session_id"]
        assert trail.events[-1].actor_user_id == tenant.user("owner")
    assert SECRET_TEXT not in f"{trail.events}"


def test_sharing_through_the_live_connection_is_recorded_too(
    client: TestClient, tenant: Tenant, trail: Trail
) -> None:
    session = tenant.session(client)
    with client.websocket_connect(f"/v1/sessions/{session}/ws", headers=tenant.owner) as socket:
        socket.send_json({"type": "share", "is_shared": True, "collaborators": []})
        while socket.receive_json().get("event_type") != "session_updated":
            pass
    shared = [event for event in trail.events if event.event_type == "session.shared"]
    assert [event.session_id for event in shared] == [session]
    assert shared[0].metadata == {"fields": ["collaborators", "is_shared"]}
