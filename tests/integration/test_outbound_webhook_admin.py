"""An administrator sees what became of a webhook's reports, repairs the webhook and sends again,
through the real application."""

from __future__ import annotations

import os
import uuid
from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest
from api.db.models import OrganizationModel, OutboundDeliveryModel
from api.db.session import DatabaseSessionManager
from api.main import app
from api.services import outbound_webhooks

TEST_DB_URL = os.getenv("TEST_DATABASE_URL", "")
ADMIN_DB_URL = os.getenv("ADMIN_DATABASE_URL", "")
needs_db = pytest.mark.skipif(
    not (TEST_DB_URL and ADMIN_DB_URL), reason="TEST/ADMIN_DATABASE_URL not configured"
)


class Receiver:
    """The other end: whatever is not at ``/new`` answers 503."""

    def __init__(self) -> None:
        self.got: list[tuple[str, dict[str, str], bytes]] = []

    async def post(
        self, url: str, *, content: bytes, headers: dict[str, str], **_: Any
    ) -> tuple[int, str]:
        self.got.append((url, headers, content))
        return (200 if url.endswith("/new") else 503), ""


@pytest.fixture
def receiver(monkeypatch: pytest.MonkeyPatch) -> Receiver:
    made = Receiver()

    async def public(url: str) -> None:
        return None

    monkeypatch.setattr(outbound_webhooks, "safe_post", made.post)
    monkeypatch.setattr(outbound_webhooks, "resolve_public_target", public)
    monkeypatch.setattr(outbound_webhooks, "MAX_ATTEMPTS", 1)
    return made


@pytest.fixture(params=["memory", pytest.param("postgres", marks=needs_db)])
async def org(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[str]:
    outbound_webhooks.reset_memory()
    name = f"org_hooks_{uuid.uuid4().hex[:8]}"
    db = None
    if request.param == "postgres":
        db, admin = DatabaseSessionManager(TEST_DB_URL), DatabaseSessionManager(ADMIN_DB_URL)
        async with admin.session() as session:
            session.add(OrganizationModel(id=name, name=name, slug=name.replace("_", "-")))
        await admin.close()
    monkeypatch.setattr(app.state, "db_manager", db, raising=False)
    monkeypatch.setattr(app.state, "audit_service", None, raising=False)
    yield name
    if db is not None:
        await db.close()


def _client(org: str, role: str = "admin") -> httpx.AsyncClient:
    headers = {"X-Tenant-Org-Id": org, "X-Tenant-User-Id": f"u_{org}", "X-User-Role": role}
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test", headers=headers
    )


async def test_a_failing_webhook_is_repaired_and_its_report_sent_again(
    org: str, receiver: Receiver
) -> None:
    async with _client(org) as admin:
        created = (
            await admin.post(
                "/v1/admin/webhooks",
                json={"url": "https://hooks.example.test/old", "events": ["turn.completed"]},
            )
        ).json()
        hook = f"/v1/admin/webhooks/{created['id']}"

        tried = (await admin.post(f"{hook}/test")).json()
        assert (tried["event"], tried["status"], tried["last_error"]) == (
            "webhook.test",
            "failed",
            "HTTP 503",
        )
        assert (await admin.get(f"{hook}/deliveries")).json()["deliveries"] == [tried]

        rotated = (await admin.post(f"{hook}/secret")).json()
        assert rotated["secret"] != created["secret"]
        assert rotated["secret_fingerprint"] != created["secret_fingerprint"]
        moved = await admin.patch(hook, json={"url": "https://hooks.example.test/new"})
        assert moved.json()["events"] == ["turn.completed"]

        again = (await admin.post(f"{hook}/deliveries/{tried['id']}/resend")).json()
        assert (again["id"], again["status"], again["last_error"]) == (tried["id"], "delivered", "")

        url, headers, body = receiver.got[-1]
        assert url.endswith("/new") and headers["X-Majordome-Delivery"] == tried["id"]
        signed = outbound_webhooks.sign(
            rotated["secret"], int(headers["X-Majordome-Timestamp"]), body
        )
        assert headers["X-Majordome-Signature"] == signed

        off = await admin.patch(hook, json={"enabled": False})
        assert off.json()["enabled"] is False
        sent = len(receiver.got)
        assert (await admin.post(f"{hook}/test")).status_code == 409
        assert (await admin.post(f"{hook}/deliveries/{tried['id']}/resend")).status_code == 409
        assert len(receiver.got) == sent
        assert (await admin.patch(hook, json={"url": "http://plain.test"})).status_code == 422
        assert (await admin.patch(hook, json={"events": ["nope"]})).status_code == 422


@pytest.mark.parametrize("role", ["member", "stranger"])
async def test_only_the_organizations_administrators_reach_its_webhooks(
    org: str, receiver: Receiver, role: str
) -> None:
    async with _client(org) as admin:
        created = (
            await admin.post(
                "/v1/admin/webhooks",
                json={"url": "https://hooks.example.test/old", "events": ["turn.completed"]},
            )
        ).json()
        hook = f"/v1/admin/webhooks/{created['id']}"
        report = (await admin.post(f"{hook}/test")).json()["id"]

    who, expected = (org, 403) if role == "member" else ("org_other", 404)
    async with _client(who, "member" if role == "member" else "admin") as other:
        answers = [
            await other.patch(hook, json={"enabled": False}),
            await other.post(f"{hook}/secret"),
            await other.post(f"{hook}/test"),
            await other.get(f"{hook}/deliveries"),
            await other.post(f"{hook}/deliveries/{report}/resend"),
        ]
    assert [a.status_code for a in answers] == [expected] * 5


async def _make_due(org: str, delivery_id: str, at: int) -> None:
    if not isinstance(app.state.db_manager, DatabaseSessionManager):
        next(d for d in outbound_webhooks._memory_deliveries if d["id"] == delivery_id)[
            "next_attempt_at"
        ] = at
        return
    async with app.state.db_manager.session(tenant_org_id=org) as session:
        row = await session.get(OutboundDeliveryModel, delivery_id)
        row.next_attempt_at = at


async def test_a_switched_off_webhooks_reports_do_not_hold_back_the_others(
    org: str, receiver: Receiver, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(outbound_webhooks, "MAX_ATTEMPTS", 5)
    async with _client(org) as admin:
        hooks, reports = [], []
        for path in ("off", "on"):
            body = {"url": f"https://hooks.example.test/{path}", "events": ["turn.completed"]}
            hooks.append((await admin.post("/v1/admin/webhooks", json=body)).json()["id"])
            reports.append((await admin.post(f"/v1/admin/webhooks/{hooks[-1]}/test")).json()["id"])
        await admin.patch(f"/v1/admin/webhooks/{hooks[0]}", json={"enabled": False})
    # Older than any other due report, the switched off webhook's the oldest.
    for due, report in enumerate(reports, start=1):
        await _make_due(org, report, due)
    sent = len(receiver.got)
    owner = DatabaseSessionManager(ADMIN_DB_URL) if app.state.db_manager else None

    await outbound_webhooks.retry_due(owner, app.state.db_manager, limit=1)

    assert [url for url, _, _ in receiver.got[sent:]] == ["https://hooks.example.test/on"]
    # The held report is deleted with its webhook, which leaves nothing due behind.
    async with _client(org) as admin:
        for hook in hooks:
            await admin.delete(f"/v1/admin/webhooks/{hook}")
    if owner is not None:
        await owner.close()
