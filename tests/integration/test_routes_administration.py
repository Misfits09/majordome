"""Administering an organization and its teams, through the application as it starts."""

from __future__ import annotations

import time
from typing import Any
from unittest.mock import AsyncMock
from urllib.parse import parse_qs, urlsplit

import pytest
from api.main import app
from api.routers import knowledge
from api.services import slack_connection, slack_routing
from api.services.credentials import get_user_credential, store_user_credential
from api.services.knowledge_import import ImportedDocument
from api.services.slack_bots import OAuthClient, SlackBotRecord, SlackBotStore, SlackTokens
from fastapi.testclient import TestClient

from specifications.interfaces.llm import UsageEvent
from tests.support.real_app import (
    Tenant,
    anonymous_is_refused,
    client,
    database,
    tenant,
)

__all__ = ["client", "tenant"]

KEY = "sk-invented-first-key-000000"
NEW_KEY = "sk-invented-second-key-111111"


def _team(client: TestClient, tenant: Tenant) -> str:
    """A team led by ``lead``; ``colleague`` is a member of the organization outside it."""
    for name in ("lead", "colleague"):
        assert client.get("/v1/me/access", headers=tenant.headers(name)).status_code == 200
    created = client.post("/v1/teams", json={"name": "Platform"}, headers=tenant.admin)
    assert created.status_code in (200, 201), created.text
    team_id: str = created.json()["id"]
    joined = client.put(
        f"/v1/teams/{team_id}/members/{tenant.user('lead')}",
        json={"role": "admin"},
        headers=tenant.admin,
    )
    assert joined.status_code in (200, 201), joined.text
    return team_id


def test_an_invitation_is_listed_and_withdrawn_by_an_administrator(
    client: TestClient, tenant: Tenant, monkeypatch: pytest.MonkeyPatch
) -> None:
    invites = "/v1/admin/invites"
    anonymous_is_refused(client, monkeypatch, ("GET", invites), ("DELETE", f"{invites}/none"))
    assert client.get(invites, headers=tenant.owner).status_code == 403
    assert client.delete(f"{invites}/none", headers=tenant.owner).status_code == 403
    theirs = {"email": "friend@example.com"}
    assert client.post(invites, json=theirs, headers=tenant.owner).status_code == 403
    if database() is None:
        assert client.get(invites, headers=tenant.admin).status_code == 503
        assert client.delete(f"{invites}/none", headers=tenant.admin).status_code == 503
        return
    created = client.post(invites, json={"email": "new@example.com"}, headers=tenant.admin)
    assert created.status_code == 200, created.text
    (listed,) = client.get(invites, headers=tenant.admin).json()["invites"]
    assert listed["email"] == "new@example.com"

    withdraw = f"{invites}/{listed['id']}"
    assert client.delete(withdraw, headers=tenant.owner).status_code == 403
    assert client.delete(withdraw, headers=tenant.admin).status_code == 200
    assert client.get(invites, headers=tenant.admin).json()["invites"] == []
    assert client.delete(withdraw, headers=tenant.admin).status_code == 404


def test_a_team_is_run_by_its_administrators(
    client: TestClient, tenant: Tenant, monkeypatch: pytest.MonkeyPatch
) -> None:
    team_id = _team(client, tenant)
    lead, outsider = tenant.headers("lead"), tenant.colleague
    team = f"/v1/teams/{team_id}"

    anonymous_is_refused(client, monkeypatch, ("GET", f"{team}/candidates"))
    assert client.get(f"{team}/candidates", headers=outsider).status_code == 403
    candidates = client.get(f"{team}/candidates", headers=lead)
    assert candidates.status_code == 200, candidates.text
    found = {member["user_id"] for member in candidates.json()["members"]}
    assert tenant.user("lead") not in found
    if database() is not None:
        assert tenant.user("colleague") in found

    added = client.post(
        f"{team}/sandboxes", json={"name": "Build", "image": "acme/build:1"}, headers=lead
    )
    assert added.status_code in (200, 201), added.text
    sandbox = f"{team}/sandboxes/{added.json()['id']}"
    assert client.patch(sandbox, json={"name": "Taken"}, headers=outsider).status_code == 403
    renamed = client.patch(sandbox, json={"name": "Build and test"}, headers=lead)
    assert renamed.status_code == 200, renamed.text
    listed = client.get("/v1/sandboxes", headers=lead).text
    assert "Build and test" in listed and "Taken" not in listed

    stored = client.post(
        f"{team}/credentials", json={"provider": "anthropic", "api_key": KEY}, headers=lead
    )
    assert stored.status_code in (200, 201), stored.text
    credential = f"{team}/credentials/{stored.json()['id']}"
    for who in (outsider, tenant.viewer):
        assert client.patch(credential, json={"label": "x"}, headers=who).status_code == 403
        rotate = client.post(f"{credential}/rotate", json={"api_key": NEW_KEY}, headers=who)
        assert rotate.status_code == 403
    changed = client.patch(credential, json={"label": "Team key"}, headers=lead)
    assert changed.status_code == 200 and changed.json()["label"] == "Team key", changed.text
    assert changed.json()["fingerprint"] == stored.json()["fingerprint"]
    rotated = client.post(f"{credential}/rotate", json={"api_key": NEW_KEY}, headers=lead)
    assert rotated.status_code == 200, rotated.text
    assert rotated.json()["fingerprint"] != stored.json()["fingerprint"]
    after = client.get(f"{team}/credentials", headers=lead).text
    assert rotated.json()["fingerprint"] in after and NEW_KEY not in after

    shared = client.post(
        "/v1/admin/credentials",
        json={"provider": "openai", "api_key": KEY},
        headers=tenant.admin,
    )
    assert shared.status_code in (200, 201), shared.text
    one = f"/v1/admin/credentials/{shared.json()['id']}"
    # Running a team gives no say over the organization's keys.
    assert client.patch(one, json={"label": "Taken"}, headers=lead).status_code == 403
    relabelled = client.patch(one, json={"label": "Shared key"}, headers=tenant.admin)
    assert relabelled.status_code == 200, relabelled.text
    kept = client.get("/v1/admin/credentials", headers=tenant.admin).text
    assert "Shared key" in kept and "Taken" not in kept


def test_a_member_rotates_their_own_key_and_nobody_elses(
    client: TestClient, tenant: Tenant, monkeypatch: pytest.MonkeyPatch
) -> None:
    stored = client.post(
        "/v1/user/credentials", json={"provider": "anthropic", "api_key": KEY}, headers=tenant.owner
    )
    assert stored.status_code in (200, 201), stored.text
    rotate = f"/v1/user/credentials/{stored.json()['id']}/rotate"
    body = {"api_key": NEW_KEY}

    anonymous_is_refused(client, monkeypatch, ("POST", rotate))
    assert client.post(rotate, json=body, headers=tenant.colleague).status_code == 404
    assert client.post(rotate, json=body, headers=tenant.demoted).status_code == 403
    kept = client.get("/v1/user/credentials", headers=tenant.owner).text
    assert stored.json()["fingerprint"] in kept

    rotated = client.post(rotate, json=body, headers=tenant.owner)
    assert rotated.status_code == 200, rotated.text
    after = client.get("/v1/user/credentials", headers=tenant.owner).text
    assert rotated.json()["fingerprint"] in after and stored.json()["fingerprint"] not in after


def test_an_administrator_changes_a_spend_limit(
    client: TestClient, tenant: Tenant, monkeypatch: pytest.MonkeyPatch
) -> None:
    limits = "/v1/admin/spend-limits"
    created = client.post(
        limits,
        json={"subject_kind": "org", "period": "month", "amount_usd": 25},
        headers=tenant.admin,
    )
    assert created.status_code == 200, created.text
    one = f"{limits}/{created.json()['id']}"

    anonymous_is_refused(client, monkeypatch, ("PATCH", one))
    assert client.patch(one, json={"amount_usd": 9000}, headers=tenant.owner).status_code == 403
    assert client.patch(one, json={"amount_usd": 40}, headers=tenant.admin).status_code == 200
    (kept,) = client.get(limits, headers=tenant.admin).json()
    assert kept["amount_usd"] == 40


def test_a_limit_added_today_shows_what_this_month_already_spent(
    client: TestClient, tenant: Tenant
) -> None:
    assert client.get("/v1/me/access", headers=tenant.owner).status_code == 200
    spent = UsageEvent(tenant.org, tenant.user("owner"), "m", 1, 1, cost_usd=900.0)
    assert client.portal is not None
    client.portal.call(app.state.usage_ledger.record, spent)

    created = client.post(
        "/v1/admin/spend-limits",
        json={"subject_kind": "org", "period": "month", "amount_usd": 1000},
        headers=tenant.admin,
    )

    assert created.status_code == 200, created.text
    (listed,) = client.get("/v1/admin/spend-limits", headers=tenant.admin).json()
    assert listed["spent_usd"] == 900.0


def test_an_administrator_subscribes_and_unsubscribes_an_address(
    client: TestClient, tenant: Tenant, monkeypatch: pytest.MonkeyPatch
) -> None:
    hooks = "/v1/admin/webhooks"
    body = {"url": "https://93.184.215.14/hooks", "events": ["turn.completed"]}
    anonymous_is_refused(client, monkeypatch, ("GET", hooks), ("POST", hooks))
    assert client.post(hooks, json=body, headers=tenant.owner).status_code == 403
    assert client.get(hooks, headers=tenant.owner).status_code == 403

    created = client.post(hooks, json=body, headers=tenant.admin)
    assert created.status_code == 201, created.text
    (listed,) = client.get(hooks, headers=tenant.admin).json()["webhooks"]
    assert listed["url"] == body["url"] and created.json()["secret"] not in str(listed)

    one = f"{hooks}/{listed['id']}"
    assert client.delete(one, headers=tenant.owner).status_code == 403
    assert client.delete(one, headers=tenant.admin).status_code == 204
    assert client.get(hooks, headers=tenant.admin).json()["webhooks"] == []
    assert client.delete(one, headers=tenant.admin).status_code == 404


def test_what_the_setup_screens_read(
    client: TestClient, tenant: Tenant, monkeypatch: pytest.MonkeyPatch
) -> None:
    admin_only = ("/v1/admin/setup-health", "/v1/admin/slack/workspace")
    anyone = ("/v1/skills/starter", "/v1/missions/caller-address", "/v1/harness")
    anonymous_is_refused(client, monkeypatch, *[("GET", path) for path in (*admin_only, *anyone)])
    for path in admin_only:
        assert client.get(path, headers=tenant.owner).status_code == 403, path

    health = client.get("/v1/admin/setup-health", headers=tenant.admin)
    assert health.status_code == 200 and health.json(), health.text
    workspace = client.get("/v1/admin/slack/workspace", headers=tenant.admin).json()
    assert workspace["bound_to_this_org"] is False and not workspace["bound_org_id"]

    skills = client.get("/v1/skills/starter", headers=tenant.owner).json()
    chosen = skills[0]["name"]
    saved = client.put(
        "/v1/admin/settings/general",
        json={"config": {"starter_skills": [chosen]}},
        headers=tenant.admin,
    )
    assert saved.status_code == 200, saved.text
    after = client.get("/v1/skills/starter", headers=tenant.owner).json()
    assert [s["name"] for s in after if s["enabled"]] == [chosen]

    address = client.get("/v1/missions/caller-address", headers=tenant.owner)
    assert address.json() == {"address": "testclient"}
    harness = client.get("/v1/harness", headers=tenant.owner).json()
    assert harness["kinds"] and harness["subscriptions_allowed"] is False


def test_a_subscription_is_only_usable_once_its_owner_accepts_the_notice(
    client: TestClient, tenant: Tenant, monkeypatch: pytest.MonkeyPatch
) -> None:
    allowed = client.put(
        "/v1/admin/settings/harness",
        json={"config": {"allow_subscriptions": True}},
        headers=tenant.admin,
    )
    assert allowed.status_code == 200, allowed.text
    token = "sk-ant-oat01-INVENTED-SUBSCRIPTION-0000000000"
    refused = client.post(
        "/v1/harness/subscriptions",
        json={"token": token, "accept_terms": True},
        headers=tenant.demoted,
    )
    assert refused.status_code == 403, refused.text
    connected = client.post(
        "/v1/harness/subscriptions",
        json={"token": token, "accept_terms": True},
        headers=tenant.owner,
    )
    assert connected.status_code == 200, connected.text
    accept = f"/v1/harness/subscriptions/{connected.json()['id']}/accept-terms"

    anonymous_is_refused(client, monkeypatch, ("POST", accept))
    assert client.post(accept, headers=tenant.colleague).status_code == 404
    assert client.post(accept, headers=tenant.demoted).status_code == 403
    accepted = client.post(accept, headers=tenant.owner)
    assert accepted.status_code == 200 and accepted.json()["terms_accepted"] is True
    assert token not in accepted.text

    one = accept.removesuffix("/accept-terms")
    anonymous_is_refused(client, monkeypatch, ("DELETE", one))
    assert client.delete(one, headers=tenant.colleague).status_code == 404
    assert client.delete(one, headers=tenant.demoted).status_code == 403
    assert client.delete(one, headers=tenant.owner).status_code == 204
    assert client.delete(one, headers=tenant.owner).status_code == 404


def test_the_runner_package_is_the_one_bundled_and_no_other_file(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    from api.routers import harness

    wheel = tmp_path / "majordome_runner-1.0-py3-none-any.whl"
    wheel.write_bytes(b"invented wheel")
    (tmp_path / "secret.txt").write_text("not for download")
    monkeypatch.setattr(harness, "_bundled_wheel", lambda: wheel)
    # A runner is installed before it has any token: the package is public by design.
    for name in ("DEV_AUTH_BYPASS", "MAJORDOME_TRUST_PROXY_HEADERS"):
        monkeypatch.delenv(name, raising=False)

    served = client.get(f"/v1/runners/package/{wheel.name}")
    assert served.status_code == 200 and served.content == b"invented wheel"
    assert client.get("/v1/runners/package/secret.txt").status_code == 404


def test_slack_routing_is_tried_and_reviewed_by_administrators(
    client: TestClient, tenant: Tenant, monkeypatch: pytest.MonkeyPatch
) -> None:
    router = {
        "classifier_agent_id": "persona-general",
        "routes": [{"name": "code", "description": "Code", "agent_id": "persona-general"}],
    }
    # The organization exists in the database once one of its people has called.
    assert client.get("/v1/me/access", headers=tenant.admin).status_code == 200
    store = SlackBotStore(database())
    monkeypatch.setattr(app.state, "slack_bot_store", store, raising=False)
    bot = tenant.run(
        client,
        lambda: store.create(
            SlackBotRecord(id="", org_id=tenant.org, name="Ops", router=router),
            SlackTokens("xoxb-invented", "xapp-invented"),
        ),
    )
    try:
        base = f"/v1/admin/slack/bots/{bot.id}"
        body = {"text": "Why does this Python fail?"}

        async def classify(*_: object, **__: object) -> Any:
            return slack_routing.RouterClassification(route="code", confidence=0.9, reason="Python")

        monkeypatch.setattr(slack_routing, "generate_structured", classify)
        tenant.run(
            client,
            lambda: slack_routing.record_route_decision(
                database(),
                org_id=tenant.org,
                bot_id=bot.id,
                channel_id="C1",
                thread_ts="1.0",
                slack_user_id="U1",
                excerpt="Why does this fail?",
                route="code",
                applied="code",
                confidence=0.9,
                reason="Python",
                model="stub",
                latency_ms=3,
            ),
        )
        anonymous_is_refused(client, monkeypatch, ("GET", f"{base}/decisions"))
        assert client.get(f"{base}/decisions", headers=tenant.owner).status_code == 403
        assert client.post(f"{base}/router/try", json=body, headers=tenant.owner).status_code == 403

        tried = client.post(f"{base}/router/try", json=body, headers=tenant.admin)
        assert tried.status_code == 200 and tried.json()["applied"] == "code", tried.text
        (decision,) = client.get(f"{base}/decisions", headers=tenant.admin).json()
        assert decision["excerpt"] == "Why does this fail?"
    finally:
        # A later application would connect an enabled bot to Slack.
        tenant.run(client, lambda: store.delete(tenant.org, bot.id))


def test_a_member_connects_the_slack_account_they_approved_and_nobody_else_can(
    client: TestClient, tenant: Tenant, monkeypatch: pytest.MonkeyPatch
) -> None:
    if database() is None:
        pytest.skip("connected Slack accounts are kept in PostgreSQL only")
    workspace, slack_user = tenant.user("T"), tenant.user("U")
    granted = {
        "ok": True,
        "team": {"id": workspace},
        "authed_user": {"id": slack_user, "access_token": "xoxp-invented", "scope": "search:read"},
    }
    exchange = AsyncMock(return_value=granted)
    monkeypatch.setattr(slack_connection.AsyncWebClient, "oauth_v2_access", exchange)
    for headers in (tenant.owner, tenant.colleague):
        assert client.get("/v1/me/access", headers=headers).status_code == 200
    store = SlackBotStore(database())
    monkeypatch.setattr(app.state, "slack_bot_store", store, raising=False)
    bot = tenant.run(
        client,
        lambda: store.create(
            SlackBotRecord(id="", org_id=tenant.org, name="Ops", team_id=workspace),
            SlackTokens("xoxb-invented", "xapp-invented"),
        ),
    )
    try:
        tenant.run(
            client,
            lambda: store.set_oauth_client(tenant.org, bot.id, OAuthClient("1.2", "invented")),
        )
        start = "/v1/slack/connect/start?return_to=/chat/s1"
        assert client.post(start, headers=tenant.viewer).status_code == 403
        started = client.post(start, headers=tenant.owner)
        assert started.status_code == 200, started.text
        (state,) = parse_qs(urlsplit(started.json()["authorization_url"]).query)["state"]

        def come_back(headers: dict[str, str]) -> str:
            answer = client.get(
                "/v1/slack/connect/callback",
                params={"state": state, "code": "invented"},
                headers=headers,
                follow_redirects=False,
            )
            assert answer.status_code == 307, answer.text
            return answer.headers["location"]

        def connected(headers: dict[str, str]) -> str | None:
            status = client.get("/v1/slack/connection", headers=headers).json()
            return status["slack_user_id"] if status["connected"] else None

        anonymous_is_refused(client, monkeypatch, ("GET", "/v1/slack/connect/callback"))
        assert come_back(tenant.colleague).startswith("/chat/s1?slack=failed&")
        assert exchange.await_count == 0 and connected(tenant.colleague) is None

        assert come_back(tenant.owner) == "/chat/s1?slack=connected"
        assert connected(tenant.owner) == slack_user and connected(tenant.colleague) is None
    finally:
        # A later application would connect an enabled bot to Slack.
        tenant.run(client, lambda: store.delete(tenant.org, bot.id))


def test_a_member_disconnects_their_own_slack_account_and_no_other(
    client: TestClient, tenant: Tenant, monkeypatch: pytest.MonkeyPatch
) -> None:
    revoke = AsyncMock()
    monkeypatch.setattr(slack_connection.AsyncWebClient, "auth_revoke", revoke)
    assert client.get("/v1/me/access", headers=tenant.owner).status_code == 200
    owner = tenant.user("owner")
    tenant.run(
        client,
        lambda: store_user_credential(
            db_mgr=database(),
            user_id=owner,
            org_id=tenant.org,
            provider=slack_connection.SLACK_CREDENTIAL,
            secret="xoxp-invented",
            metadata={},
        ),
    )

    def kept() -> Any:
        return tenant.run(
            client,
            lambda: get_user_credential(
                database(), owner, slack_connection.SLACK_CREDENTIAL, org_id=tenant.org
            ),
        )

    anonymous_is_refused(client, monkeypatch, ("DELETE", "/v1/slack/connection"))
    theirs = client.delete("/v1/slack/connection", headers=tenant.colleague)
    assert theirs.json() == {"disconnected": False} and kept() is not None
    mine = client.delete("/v1/slack/connection", headers=tenant.owner)
    assert mine.json() == {"disconnected": True} and kept() is None
    assert revoke.await_count == 1


class _Discord:
    """The deployment's chat bridges with Discord configured for one organization."""

    def __init__(self, org_id: str) -> None:
        self.org_id = org_id

    def configured(self) -> tuple[str, ...]:
        return ("discord",)


def test_a_member_links_and_unlinks_a_chat_account(
    client: TestClient, tenant: Tenant, monkeypatch: pytest.MonkeyPatch
) -> None:
    from api.services import chat_links

    monkeypatch.setattr(app.state, "chat_bridges", _Discord(tenant.org), raising=False)
    codes, accounts = "/v1/chat/link-codes", "/v1/chat/accounts"
    anonymous_is_refused(
        client, monkeypatch, ("POST", codes), ("GET", accounts), ("DELETE", f"{accounts}/discord")
    )
    assert client.post(codes, headers=tenant.viewer).status_code == 403
    issued = client.post(codes, headers=tenant.owner)
    assert issued.status_code == 200 and issued.json()["expires_at"] > time.time(), issued.text
    redeemed = tenant.run(
        client,
        lambda: chat_links.link_with_code(
            database(), tenant.org, "discord", "D1", "octo", issued.json()["code"]
        ),
    )
    assert redeemed

    def linked(headers: dict[str, str]) -> bool:
        (account,) = client.get(accounts, headers=headers).json()["accounts"]
        return bool(account["linked"])

    assert linked(tenant.owner) and not linked(tenant.colleague)
    theirs = client.delete(f"{accounts}/discord", headers=tenant.colleague)
    assert theirs.json() == {"unlinked": False} and linked(tenant.owner)
    assert client.delete(f"{accounts}/discord", headers=tenant.owner).json() == {"unlinked": True}
    assert not linked(tenant.owner)


def test_knowledge_is_imported_and_deleted_by_those_who_manage_it(
    client: TestClient, tenant: Tenant, monkeypatch: pytest.MonkeyPatch
) -> None:
    created = client.post("/v1/knowledge/bases", json={"name": "Runbooks"}, headers=tenant.admin)
    assert created.status_code in (200, 201), created.text
    base = f"/v1/knowledge/bases/{created.json()['id']}"
    page = ImportedDocument("Restart", "Restart the worker.", "web", notice="Cut at 2 MB.")
    monkeypatch.setattr(knowledge, "import_url", AsyncMock(return_value=[page]))
    body = {"kind": "url", "url": "https://docs.example.com/restart"}

    anonymous_is_refused(client, monkeypatch, ("POST", f"{base}/import"), ("DELETE", base))
    for who in (tenant.viewer, tenant.owner):
        refused = client.delete(base, headers=who)
        assert refused.status_code == 403, refused.text
        if database() is not None:
            assert client.post(f"{base}/import", json=body, headers=who).status_code == 403
    assert "Runbooks" in client.get("/v1/knowledge/bases", headers=tenant.admin).text

    imported = client.post(f"{base}/import", json=body, headers=tenant.admin)
    if database() is None:
        assert imported.status_code == 503, imported.text
    else:
        assert imported.status_code == 200, imported.text
        assert imported.json()["notices"] == ["Cut at 2 MB."]
        found = client.post(f"{base}/query", json={"query": "worker"}, headers=tenant.admin)
        assert "Restart the worker." in found.text, found.text
    assert client.delete(base, headers=tenant.admin).status_code == 200
    assert created.json()["id"] not in client.get("/v1/knowledge/bases", headers=tenant.admin).text


def test_an_administrator_starts_the_sign_in_of_a_shared_mcp_server(
    client: TestClient, tenant: Tenant, monkeypatch: pytest.MonkeyPatch
) -> None:
    server = {
        "name": "Tracker",
        "transport": "streamable_http",
        "endpoint_or_command": "https://93.184.215.14/mcp",
        "auth": {
            "auth_type": "oauth2",
            "oauth_authorization_url": "https://93.184.215.14/authorize",
            "oauth_token_url": "https://93.184.215.14/token",
            "oauth_client_id": "invented-client",
            "oauth_client_method": "manual",
        },
    }
    created = client.post("/v1/mcp/servers", json=server, headers=tenant.admin)
    assert created.status_code == 200, created.text
    authorize = f"/v1/mcp/servers/{created.json()['id']}/oauth/authorize"
    try:
        anonymous_is_refused(client, monkeypatch, ("GET", authorize))
        refused = client.get(authorize, headers=tenant.owner, follow_redirects=False)
        assert refused.status_code == 403 and not refused.cookies, refused.text
        started = client.get(authorize, headers=tenant.admin, follow_redirects=False)
        assert started.status_code in (302, 307), started.text
        assert started.headers["location"].startswith("https://93.184.215.14/authorize?")
        assert started.cookies, "the callback is bound to this browser"
    finally:
        client.delete(f"/v1/mcp/servers/{created.json()['id']}", headers=tenant.admin)


def test_a_proposal_is_seeded_in_development_only(
    client: TestClient, tenant: Tenant, monkeypatch: pytest.MonkeyPatch
) -> None:
    agent = client.post(
        "/v1/agents",
        json={
            "id": tenant.user("reviewer"),
            "name": "Reviewer",
            "role_title": "Code reviewer",
            "system_prompt": "Review the diff carefully.",
        },
        headers=tenant.admin,
    )
    assert agent.status_code in (200, 201), agent.text
    seed = f"/v1/dev/agents/{agent.json()['id']}/proposals"
    body = {"old_text": "carefully", "new_text": "line by line", "summary": "Be thorough"}

    anonymous_is_refused(client, monkeypatch, ("POST", seed))
    with monkeypatch.context() as production:
        production.setenv("ENVIRONMENT", "production")
        assert client.post(seed, json=body, headers=tenant.admin).status_code in (401, 404)
    seeded = client.post(seed, json=body, headers=tenant.admin)
    assert seeded.status_code == 200 and seeded.json()["outcome"], seeded.text
    proposals = client.get("/v1/proposals", headers=tenant.admin)
    assert "Be thorough" in proposals.text, proposals.text
