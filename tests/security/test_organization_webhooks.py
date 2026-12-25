"""A webhook delivery acts in the organization whose secret signed it, and no other."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import time
from collections.abc import Callable, Iterator
from typing import Any

import pytest
from api.db.models import WebhookSecretModel
from api.db.session import DatabaseSessionManager
from api.main import app
from api.routers import webhooks
from api.services.github_events import Delivered
from api.services.github_installations import bind_installation
from api.services.mission_runs import RunOutcome
from api.services.webhook_secrets import (
    ANY_ORG_ENV,
    WebhookSecretStore,
    has_other_organizations,
)
from fastapi.testclient import TestClient
from sqlalchemy import select, text

ORG_A, ORG_B, DEFAULT = "test_org", "other_org", "default_org"
KINDS = ("github", "gitlab", "bitbucket", "jira", "linear")
SHARED = {
    "GITHUB_WEBHOOK_SECRET": "invented-shared-github",
    "GITLAB_WEBHOOK_SECRET": "invented-shared-gitlab",
    "BITBUCKET_WEBHOOK_SECRET": "invented-shared-bitbucket",
    "JIRA_WEBHOOK_SECRET": "invented-shared-jira",
    "LINEAR_WEBHOOK_SECRET": "invented-shared-linear",
}


def _delivery(kind: str, secret: str) -> tuple[bytes, dict[str, str]]:
    """A delivery the forge would send for a new issue or merge request, signed."""
    payload: dict[str, Any] = {
        "github": {
            "action": "labeled",
            "label": {"name": "ai-fix"},
            "issue": {"number": 7, "title": "t", "labels": [{"name": "ai-fix"}]},
            "repository": {"full_name": "acme/api"},
            "sender": {"login": "dev"},
        },
        "gitlab": {
            "project": {"path_with_namespace": "acme/api"},
            "user": {"username": "dev"},
            "object_attributes": {
                "action": "merge",
                "iid": 7,
                "source_branch": "fix",
                "source_project_id": 1,
                "target_project_id": 1,
            },
        },
        "bitbucket": {
            "repository": {"full_name": "acme/api", "is_private": True},
            "actor": {"nickname": "dev"},
            "pullrequest": {"id": 7, "source": {"branch": {"name": "fix"}}},
        },
        "jira": {
            "webhookEvent": "jira:issue_created",
            "issue": {"key": "ACME-1", "fields": {"summary": "t"}},
        },
        "linear": {"type": "Issue", "action": "create", "data": {"identifier": "ACME-1"}},
    }[kind]
    body = json.dumps(payload).encode()
    digest = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    headers = {
        "github": {"X-GitHub-Event": "issues", "X-Hub-Signature-256": f"sha256={digest}"},
        "gitlab": {"X-Gitlab-Event": "Merge Request Hook", "X-Gitlab-Token": secret},
        "bitbucket": {
            "X-Event-Key": "pullrequest:fulfilled",
            "X-Hub-Signature": f"sha256={digest}",
        },
        "jira": {"X-Hub-Signature": f"sha256={digest}"},
        "linear": {"Linear-Signature": digest},
    }[kind]
    return body, headers


def _as(org: str, role: str = "admin") -> dict[str, str]:
    return {
        "X-Tenant-User-Id": f"{role}_of_{org}",
        "X-Tenant-Org-Id": org,
        "X-User-Role": role,
    }


@pytest.fixture
def reached(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The organizations deliveries acted in."""
    orgs: list[str] = []

    async def followers(_app: Any, org_id: str, _event: Any) -> Delivered:
        orgs.append(org_id)
        return Delivered()

    async def missions(_app: Any, _event: Any, org_id: str | None = None) -> RunOutcome:
        orgs.append(org_id or DEFAULT)
        return RunOutcome("ignored", reason="recorded")

    async def sources(_db: Any, org_id: str, *_: Any) -> list[str]:
        orgs.append(org_id)
        return []

    monkeypatch.setattr(webhooks, "bring_forward", sources)
    monkeypatch.setattr(webhooks, "deliver_repo_event", followers)
    monkeypatch.setattr(webhooks, "receive_trigger_event", missions)
    for name, value in SHARED.items():
        monkeypatch.setenv(name, value)
    monkeypatch.delenv(ANY_ORG_ENV, raising=False)
    monkeypatch.delenv("MAJORDOME_WEBHOOK_ORG_ID", raising=False)
    return orgs


@pytest.fixture
def client(reached: list[str]) -> Iterator[TestClient]:
    with TestClient(app) as running:
        yield running
        for org in (ORG_A, ORG_B, DEFAULT):
            running.delete("/v1/admin/webhook-secret", headers=_as(org))


def _own_secret(client: TestClient, org: str) -> str:
    made = client.post("/v1/admin/webhook-secret", headers=_as(org))
    assert made.status_code == 200, made.text
    return str(made.json()["secret"])


def _send(client: TestClient, path: str, kind: str, secret: str) -> int:
    body, headers = _delivery(kind, secret)
    return client.post(path, content=body, headers=headers).status_code


@pytest.mark.parametrize("kind", KINDS)
def test_an_organizations_secret_opens_its_own_address_only(
    client: TestClient, reached: list[str], kind: str
) -> None:
    secret_a, _ = _own_secret(client, ORG_A), _own_secret(client, ORG_B)

    assert _send(client, f"/v1/webhooks/{kind}/{ORG_B}", kind, secret_a) == 401
    assert (
        _send(
            client, f"/v1/webhooks/{kind}/{ORG_B}", kind, SHARED[f"{kind.upper()}_WEBHOOK_SECRET"]
        )
        == 401
    )
    assert _send(client, f"/v1/webhooks/{kind}/org_without_one", kind, secret_a) == 401
    assert reached == []

    assert _send(client, f"/v1/webhooks/{kind}/{ORG_A}?org={ORG_B}", kind, secret_a) == 200
    assert reached and set(reached) == {ORG_A}


@pytest.mark.parametrize("kind", [k for k in KINDS if k != "github"])
def test_the_shared_secret_cannot_choose_among_several_organizations(
    client: TestClient, reached: list[str], monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    shared = SHARED[f"{kind.upper()}_WEBHOOK_SECRET"]

    assert _send(client, f"/v1/webhooks/{kind}?org={ORG_B}", kind, shared) == 403
    assert reached == []
    assert _send(client, f"/v1/webhooks/{kind}", kind, shared) == 200
    assert set(reached) == {DEFAULT}

    monkeypatch.setenv(ANY_ORG_ENV, "true")
    assert _send(client, f"/v1/webhooks/{kind}?org={ORG_B}", kind, shared) == 200
    assert ORG_B in reached


@pytest.mark.parametrize("kind", KINDS)
def test_an_organization_with_its_own_secret_is_closed_to_the_shared_one(
    client: TestClient, reached: list[str], monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    monkeypatch.setenv(ANY_ORG_ENV, "true")
    _own_secret(client, DEFAULT)

    shared = SHARED[f"{kind.upper()}_WEBHOOK_SECRET"]
    assert _send(client, f"/v1/webhooks/{kind}", kind, shared) == 403
    assert reached == []


def test_the_github_app_still_reaches_the_organization_of_its_installation(
    client: TestClient, reached: list[str]
) -> None:
    _own_secret(client, ORG_A)
    installation = int(time.time() * 1000) % 1_000_000_000
    assert client.portal is not None
    client.portal.call(
        bind_installation, app.state.db_manager, installation, ORG_A, "acme", "test_user"
    )
    body = json.dumps(
        {
            "action": "labeled",
            "label": {"name": "ai-fix"},
            "issue": {"number": 7, "title": "t"},
            "repository": {"full_name": "acme/api"},
            "installation": {"id": installation},
        }
    ).encode()
    digest = hmac.new(SHARED["GITHUB_WEBHOOK_SECRET"].encode(), body, hashlib.sha256)
    headers = {"X-GitHub-Event": "issues", "X-Hub-Signature-256": f"sha256={digest.hexdigest()}"}

    assert client.post("/v1/webhooks/github", content=body, headers=headers).status_code == 200
    assert reached and set(reached) == {ORG_A}


@pytest.mark.parametrize("spelling", [str, float, lambda i: [i]])
def test_an_installation_id_of_another_type_does_not_open_an_organization_with_its_own_secret(
    client: TestClient, reached: list[str], spelling: Callable[[int], Any]
) -> None:
    """What the check of the shared secret reads and where the delivery goes are one decision."""
    _own_secret(client, DEFAULT)
    installation = int(time.time() * 1000) % 1_000_000_000 + 2
    assert client.portal is not None
    client.portal.call(
        bind_installation, app.state.db_manager, installation, ORG_B, "globex", "test_user"
    )
    payload = {
        "action": "labeled",
        "label": {"name": "ai-fix"},
        "issue": {"number": 7, "title": "t"},
        "repository": {"full_name": "acme/api"},
        "installation": {"id": spelling(installation)},
    }
    body = json.dumps(payload).encode()
    digest = hmac.new(SHARED["GITHUB_WEBHOOK_SECRET"].encode(), body, hashlib.sha256)
    headers = {"X-GitHub-Event": "issues", "X-Hub-Signature-256": f"sha256={digest.hexdigest()}"}

    answer = client.post("/v1/webhooks/github", content=body, headers=headers)

    assert answer.status_code == 403, answer.text
    assert reached == []


@pytest.mark.parametrize(
    "event,fields",
    [
        ("check_suite", {"action": "completed", "check_suite": {"conclusion": "failure"}}),
        ("push", {"ref": "refs/heads/main", "after": "f" * 40}),
    ],
)
def test_an_installation_in_the_payload_does_not_override_the_address(
    client: TestClient, reached: list[str], event: str, fields: dict[str, Any]
) -> None:
    secret = _own_secret(client, ORG_A)
    installation = int(time.time() * 1000) % 1_000_000_000 + 1
    assert client.portal is not None
    client.portal.call(
        bind_installation, app.state.db_manager, installation, ORG_B, "globex", "test_user"
    )
    payload = {
        **fields,
        "repository": {"full_name": "globex/api"},
        "sender": {"login": "dev"},
        "installation": {"id": installation},
    }
    body = json.dumps(payload).encode()
    digest = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    headers = {"X-GitHub-Event": event, "X-Hub-Signature-256": f"sha256={digest}"}

    answer = client.post(f"/v1/webhooks/github/{ORG_A}", content=body, headers=headers)

    assert answer.status_code == 200, answer.text
    assert reached and set(reached) == {ORG_A}


def test_only_administrators_manage_the_secret_and_it_is_read_once(client: TestClient) -> None:
    for role in ("member", "viewer"):
        headers = _as(ORG_A, role)
        assert client.get("/v1/admin/webhook-secret", headers=headers).status_code == 403
        assert client.post("/v1/admin/webhook-secret", headers=headers).status_code == 403
        assert client.delete("/v1/admin/webhook-secret", headers=headers).status_code == 403

    secret = _own_secret(client, ORG_A)
    shown = client.get("/v1/admin/webhook-secret", headers=_as(ORG_A))
    assert shown.json()["configured"] and secret not in shown.text
    assert shown.json()["paths"]["gitlab"] == f"/v1/webhooks/gitlab/{ORG_A}"
    assert client.get("/v1/admin/webhook-secret", headers=_as(ORG_B)).json()["configured"] is False

    replaced = _own_secret(client, ORG_A)
    assert _send(client, f"/v1/webhooks/gitlab/{ORG_A}", "gitlab", secret) == 401
    assert _send(client, f"/v1/webhooks/gitlab/{ORG_A}", "gitlab", replaced) == 200
    assert client.delete("/v1/admin/webhook-secret", headers=_as(ORG_A)).status_code == 200
    assert _send(client, f"/v1/webhooks/gitlab/{ORG_A}", "gitlab", replaced) == 401


@pytest.mark.skipif(not os.getenv("TEST_DATABASE_URL"), reason="Requires disposable PostgreSQL")
async def test_the_startup_organization_counts_only_when_someone_is_in_it() -> None:
    """A single-organization deployment keeps ``?org=`` although ``default_org`` always exists."""
    db = DatabaseSessionManager(os.environ["TEST_DATABASE_URL"])
    async with db.session() as session:
        # Temporary tables shadow the real ones for this transaction only.
        for table in ("organizations", "users"):
            await session.execute(
                text(
                    f"CREATE TEMP TABLE {table} (LIKE public.{table} INCLUDING DEFAULTS) "
                    "ON COMMIT DROP"
                )
            )

        async def add_org(org: str) -> None:
            await session.execute(
                text(
                    "INSERT INTO organizations (id, name, slug, created_at, settings) "
                    "VALUES (:o, :o, :o, 0, '{}')"
                ).bindparams(o=org)
            )

        await add_org(DEFAULT)
        await add_org("acme")
        assert not await has_other_organizations(session, "acme")
        await session.execute(
            text(
                "INSERT INTO users (id, org_id, email, name, role, created_at, settings, "
                "must_change_password, failed_login_count) VALUES "
                "('u', 'default_org', 'u@example.invalid', 'u', 'member', 0, '{}', false, 0)"
            )
        )
        assert await has_other_organizations(session, "acme")
        assert await has_other_organizations(session, "elsewhere")
    await db.close()


@pytest.mark.skipif(not os.getenv("TEST_DATABASE_URL"), reason="Requires disposable PostgreSQL")
async def test_row_level_security_hides_an_organizations_secret_from_the_others(
    tenant_rows: None,
) -> None:
    db = DatabaseSessionManager(os.environ["TEST_DATABASE_URL"])
    await WebhookSecretStore(db).rotate(ORG_A, "test_user")

    for tenant in (ORG_B, None):
        async with db.session(tenant_org_id=tenant) as session:
            assert (await session.execute(select(WebhookSecretModel))).scalars().all() == []
    assert await WebhookSecretStore(db).secret(ORG_A)
    await db.close()
