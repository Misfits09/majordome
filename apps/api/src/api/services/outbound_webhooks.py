"""Webhooks that report an organization's outcomes: a turn completed or failed, a pull request
opened, a spend limit blocked a turn.

Each report is stored (``outbound_deliveries``) before it is sent, so a restart loses none, then
sent at once in the background; a failure is retried with exponential backoff by the periodic
sweeper until ``MAX_ATTEMPTS``. Requests go through the SSRF-safe client and carry an HMAC of
``<timestamp>.<body>`` with the webhook's secret (``X-Majordome-Signature: sha256=<hex>``), which
is sealed at rest and shown once, when the webhook is created.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import secrets
import time
import uuid
from dataclasses import dataclass, fields, replace
from typing import Any

from agent_core.tools.safe_http import UnsafeURLError, resolve_public_target, safe_post
from config_engine.crypto import CredentialCipher
from sqlalchemy import delete, select, update

from api.db.models import OutboundDeliveryModel, OutboundWebhookModel
from specifications.interfaces.automation import OUTBOUND_EVENTS, OutboundWebhook

logger = logging.getLogger(__name__)

MAX_ATTEMPTS = 6
# Seconds before attempt n+1: 30s, 2m, 8m, 32m, ~2h.
BACKOFF_BASE_SECONDS = 30
BACKOFF_FACTOR = 4
SEND_TIMEOUT_SECONDS = 10.0
# A claimed attempt is not taken by another sender for this long (longer than a send).
CLAIM_SECONDS = 120
# A report is a summary, never a transcript: every text field is cut to this.
MAX_FIELD_CHARS = 2000
MAX_WEBHOOKS_PER_ORG = 20

_background: set[asyncio.Task[None]] = set()
# Without a database (development and tests): webhooks by organization, with their secret.
_memory: dict[str, dict[str, tuple[OutboundWebhook, str]]] = {}
_memory_deliveries: list[dict[str, Any]] = []
# What "send a test" posts; no webhook subscribes to it.
TEST_EVENT = "webhook.test"
DELIVERIES_LISTED = 50


class OutboundWebhookError(ValueError):
    """A webhook that cannot be saved, or called, as asked."""


@dataclass(frozen=True)
class OutboundDelivery:
    """One report as an administrator sees it: what became of it, never what it said."""

    id: str
    event: str
    status: str
    attempts: int
    last_error: str
    created_at: int


@dataclass(frozen=True)
class CreatedWebhook:
    webhook: OutboundWebhook
    # Shown once: the receiver needs it to check signatures.
    secret: str


def sign(secret: str, timestamp: int, body: bytes) -> str:
    """``sha256=<hex>`` of HMAC-SHA256(secret, "<timestamp>.<body>"): the timestamp is signed
    so a captured request cannot be replayed later with a new one."""
    mac = hmac.new(secret.encode(), f"{timestamp}.".encode() + body, hashlib.sha256)
    return f"sha256={mac.hexdigest()}"


def _clamped(payload: dict[str, Any]) -> dict[str, Any]:
    return {
        key: value[:MAX_FIELD_CHARS] if isinstance(value, str) else value
        for key, value in payload.items()
    }


def _from_row(row: OutboundWebhookModel) -> OutboundWebhook:
    return OutboundWebhook(
        id=row.id,
        org_id=row.org_id,
        url=row.url,
        events=tuple(row.events or ()),
        secret_fingerprint=row.secret_fingerprint,
        enabled=row.enabled,
        description=row.description,
    )


async def _validated_url(url: str) -> str:
    url = url.strip()
    if not url.startswith("https://"):
        raise OutboundWebhookError("A webhook URL starts with https://.")
    try:
        await resolve_public_target(url)
    except UnsafeURLError as err:
        raise OutboundWebhookError(str(err)) from err
    return url


def _checked_events(events: list[str]) -> tuple[str, ...]:
    unknown = sorted(set(events) - set(OUTBOUND_EVENTS))
    if unknown or not events:
        raise OutboundWebhookError(
            f"Events are among {', '.join(OUTBOUND_EVENTS)}"
            + (f"; unknown: {', '.join(unknown)}" if unknown else ".")
        )
    return tuple(dict.fromkeys(events))


def _new_secret() -> str:
    return f"whsec_{secrets.token_urlsafe(32)}"


async def create_webhook(
    db_mgr: Any, org_id: str, url: str, events: list[str], description: str = ""
) -> CreatedWebhook:
    wanted = _checked_events(events)
    if len(await list_webhooks(db_mgr, org_id)) >= MAX_WEBHOOKS_PER_ORG:
        raise OutboundWebhookError(f"An organization has at most {MAX_WEBHOOKS_PER_ORG} webhooks.")
    secret = _new_secret()
    webhook = OutboundWebhook(
        id=f"owh_{uuid.uuid4().hex[:12]}",
        org_id=org_id,
        url=await _validated_url(url),
        events=wanted,
        secret_fingerprint=CredentialCipher.fingerprint(secret),
        description=description.strip()[:255],
    )
    if db_mgr is None:
        _memory.setdefault(org_id, {})[webhook.id] = (webhook, secret)
        return CreatedWebhook(webhook, secret)
    async with db_mgr.session(tenant_org_id=org_id) as session:
        session.add(
            OutboundWebhookModel(
                id=webhook.id,
                org_id=org_id,
                url=webhook.url,
                events=list(webhook.events),
                secret_encrypted=CredentialCipher().encrypt(secret),
                secret_fingerprint=webhook.secret_fingerprint,
                description=webhook.description,
            )
        )
    return CreatedWebhook(webhook, secret)


async def list_webhooks(db_mgr: Any, org_id: str) -> list[OutboundWebhook]:
    if db_mgr is None:
        return [hook for hook, _ in _memory.get(org_id, {}).values()]
    async with db_mgr.session(tenant_org_id=org_id) as session:
        rows = (
            await session.execute(
                select(OutboundWebhookModel).where(OutboundWebhookModel.org_id == org_id)
            )
        ).scalars()
        return [_from_row(row) for row in rows]


async def delete_webhook(db_mgr: Any, org_id: str, webhook_id: str) -> bool:
    if db_mgr is None:
        return _memory.get(org_id, {}).pop(webhook_id, None) is not None
    async with db_mgr.session(tenant_org_id=org_id) as session:
        result = await session.execute(
            delete(OutboundWebhookModel).where(
                OutboundWebhookModel.id == webhook_id, OutboundWebhookModel.org_id == org_id
            )
        )
        return bool(getattr(result, "rowcount", 0))


async def find_webhook(db_mgr: Any, org_id: str, webhook_id: str) -> OutboundWebhook | None:
    return next((h for h in await list_webhooks(db_mgr, org_id) if h.id == webhook_id), None)


async def update_webhook(
    db_mgr: Any,
    org_id: str,
    webhook_id: str,
    *,
    url: str | None = None,
    events: list[str] | None = None,
    description: str | None = None,
    enabled: bool | None = None,
) -> OutboundWebhook | None:
    """Change what is given; ``None`` when the organization has no such webhook."""
    changes: dict[str, Any] = {}
    if url is not None:
        changes["url"] = await _validated_url(url)
    if events is not None:
        changes["events"] = _checked_events(events)
    if description is not None:
        changes["description"] = description.strip()[:255]
    if enabled is not None:
        changes["enabled"] = enabled
    if db_mgr is None:
        held = _memory.get(org_id, {}).get(webhook_id)
        if held is None:
            return None
        _memory[org_id][webhook_id] = (replace(held[0], **changes), held[1])
        return _memory[org_id][webhook_id][0]
    async with db_mgr.session(tenant_org_id=org_id) as session:
        row = await session.get(OutboundWebhookModel, webhook_id)
        if row is None or row.org_id != org_id:
            return None
        for name, value in changes.items():
            setattr(row, name, list(value) if name == "events" else value)
        return _from_row(row)


async def rotate_secret(db_mgr: Any, org_id: str, webhook_id: str) -> CreatedWebhook | None:
    """A new signing secret, for what is sent from now on (queued reports included)."""
    secret = _new_secret()
    fingerprint = CredentialCipher.fingerprint(secret)
    if db_mgr is None:
        held = _memory.get(org_id, {}).get(webhook_id)
        if held is None:
            return None
        hook = replace(held[0], secret_fingerprint=fingerprint)
        _memory[org_id][webhook_id] = (hook, secret)
        return CreatedWebhook(hook, secret)
    async with db_mgr.session(tenant_org_id=org_id) as session:
        row = await session.get(OutboundWebhookModel, webhook_id)
        if row is None or row.org_id != org_id:
            return None
        row.secret_encrypted = CredentialCipher().encrypt(secret)
        row.secret_fingerprint = fingerprint
        return CreatedWebhook(_from_row(row), secret)


def _listed(row: dict[str, Any]) -> OutboundDelivery:
    return OutboundDelivery(**{field.name: row[field.name] for field in fields(OutboundDelivery)})


async def list_deliveries(db_mgr: Any, org_id: str, webhook_id: str) -> list[OutboundDelivery]:
    """The webhook's latest reports, newest first."""
    if db_mgr is None:
        mine = [
            d for d in _memory_deliveries if d["org_id"] == org_id and d["webhook_id"] == webhook_id
        ]
        return [_listed(d) for d in mine[::-1][:DELIVERIES_LISTED]]
    model = OutboundDeliveryModel
    async with db_mgr.session(tenant_org_id=org_id) as session:
        rows = await session.execute(
            select(*(getattr(model, field.name) for field in fields(OutboundDelivery)))
            .where(model.org_id == org_id, model.webhook_id == webhook_id)
            .order_by(model.created_at.desc(), model.id.desc())
            .limit(DELIVERIES_LISTED)
        )
        return [_listed(dict(row._mapping)) for row in rows]


async def _sent_now(
    db_mgr: Any, org_id: str, webhook_id: str, delivery_id: str
) -> OutboundDelivery | None:
    await attempt_delivery(db_mgr, org_id, delivery_id)
    listed = await list_deliveries(db_mgr, org_id, webhook_id)
    return next((d for d in listed if d.id == delivery_id), None)


def _require_on(hook: OutboundWebhook) -> None:
    if not hook.enabled:
        raise OutboundWebhookError("The webhook is switched off: switch it on first.")


async def send_test(db_mgr: Any, org_id: str, webhook_id: str) -> OutboundDelivery | None:
    """Post a ``webhook.test`` report now, and say what became of it."""
    hook = await find_webhook(db_mgr, org_id, webhook_id)
    if hook is None:
        return None
    _require_on(hook)
    body = {"event": TEST_EVENT, "org_id": org_id, "at": int(time.time()), "data": {}}
    delivery_id = await _queue(db_mgr, org_id, webhook_id, TEST_EVENT, body)
    return await _sent_now(db_mgr, org_id, webhook_id, delivery_id)


async def resend(
    db_mgr: Any, org_id: str, webhook_id: str, delivery_id: str
) -> OutboundDelivery | None:
    """Send a finished report again, under the same delivery id, with its retries anew."""
    hook = await find_webhook(db_mgr, org_id, webhook_id)
    if hook is None:
        return None
    _require_on(hook)
    if not await _reopen(db_mgr, org_id, webhook_id, delivery_id):
        return None
    return await _sent_now(db_mgr, org_id, webhook_id, delivery_id)


async def _reopen(db_mgr: Any, org_id: str, webhook_id: str, delivery_id: str) -> bool:
    """Queue a finished report again; ``False`` when the webhook has no such report."""
    anew = {"status": "pending", "attempts": 0, "next_attempt_at": int(time.time())}
    pending = OutboundWebhookError("The report is still being sent.")
    if db_mgr is None:
        for d in _memory_deliveries:
            if (d["id"], d["org_id"], d["webhook_id"]) == (delivery_id, org_id, webhook_id):
                if d["status"] == "pending":
                    raise pending
                d.update(anew)
                return True
        return False
    async with db_mgr.session(tenant_org_id=org_id) as session:
        # Locked, so that of two resends one sends it.
        row = await session.get(OutboundDeliveryModel, delivery_id, with_for_update=True)
        if row is None or row.org_id != org_id or row.webhook_id != webhook_id:
            return False
        if row.status == "pending":
            raise pending
        for name, value in anew.items():
            setattr(row, name, value)
    return True


# -- emitting and sending -----------------------------------------------------------------------


async def emit(db_mgr: Any, org_id: str, event: str, payload: dict[str, Any]) -> int:
    """Queue ``event`` for each of the organization's webhooks that subscribe to it and send it
    in the background; how many were queued. Never raises: a report must not fail a turn."""
    try:
        hooks = [h for h in await list_webhooks(db_mgr, org_id) if h.enabled and event in h.events]
        if not hooks:
            return 0
        body = {"event": event, "org_id": org_id, "at": int(time.time()), "data": _clamped(payload)}
        ids = [await _queue(db_mgr, org_id, hook.id, event, body) for hook in hooks]
    except Exception as err:
        logger.warning("Could not queue the %s report of %s: %s", event, org_id, err)
        return 0
    task = asyncio.create_task(_send_queued(db_mgr, org_id, ids))
    _background.add(task)
    task.add_done_callback(_background.discard)
    return len(ids)


async def _queue(
    db_mgr: Any, org_id: str, webhook_id: str, event: str, body: dict[str, Any]
) -> str:
    delivery_id = f"od_{uuid.uuid4().hex[:16]}"
    now = int(time.time())
    if db_mgr is None:
        _memory_deliveries.append(
            {"id": delivery_id, "org_id": org_id, "webhook_id": webhook_id, "event": event,
             "payload": body, "status": "pending", "attempts": 0, "next_attempt_at": now,
             "last_error": "", "created_at": now}
        )  # fmt: skip
        return delivery_id
    async with db_mgr.session(tenant_org_id=org_id) as session:
        session.add(
            OutboundDeliveryModel(
                id=delivery_id,
                org_id=org_id,
                webhook_id=webhook_id,
                event=event,
                payload=body,
                next_attempt_at=now,
            )
        )
    return delivery_id


async def _send_queued(db_mgr: Any, org_id: str, delivery_ids: list[str]) -> None:
    for delivery_id in delivery_ids:
        try:
            await attempt_delivery(db_mgr, org_id, delivery_id)
        except Exception as err:
            logger.warning("Outbound webhook delivery %s failed: %s", delivery_id, err)


async def attempt_delivery(db_mgr: Any, org_id: str, delivery_id: str) -> str:
    """Send one queued report; its status afterwards (delivered, pending or failed)."""
    loaded = await _load(db_mgr, org_id, delivery_id)
    if loaded is None:
        return "gone"
    delivery, url, secret = loaded
    body = json.dumps(delivery["payload"], separators=(",", ":"), sort_keys=True).encode()
    timestamp = int(time.time())
    headers = {
        "Content-Type": "application/json",
        "User-Agent": "Majordome-Webhooks/1",
        "X-Majordome-Event": str(delivery["event"]),
        "X-Majordome-Delivery": delivery_id,
        "X-Majordome-Timestamp": str(timestamp),
        "X-Majordome-Signature": sign(secret, timestamp, body),
    }
    error = ""
    try:
        status, _ = await safe_post(
            url, content=body, headers=headers, timeout_seconds=SEND_TIMEOUT_SECONDS
        )
        if not 200 <= status < 300:
            error = f"HTTP {status}"
    except Exception as err:
        error = f"{type(err).__name__}: {err}"[:500]
    return await _record_attempt(db_mgr, org_id, delivery_id, int(delivery["attempts"]) + 1, error)


def next_attempt_delay(attempts: int) -> int:
    return int(BACKOFF_BASE_SECONDS * BACKOFF_FACTOR ** max(0, attempts - 1))


async def _load(
    db_mgr: Any, org_id: str, delivery_id: str
) -> tuple[dict[str, Any], str, str] | None:
    if db_mgr is None:
        found = next((d for d in _memory_deliveries if d["id"] == delivery_id), None)
        hook = _memory.get(org_id, {}).get(str(found["webhook_id"])) if found else None
        if found is None or hook is None or found["status"] != "pending" or not hook[0].enabled:
            return None
        return found, hook[0].url, hook[1]
    now = int(time.time())
    async with db_mgr.session(tenant_org_id=org_id) as session:
        # Claim the attempt: moving its due time forward is atomic, so of the sender that queued
        # it and the sweepers of every replica, one sends it.
        claimed = await session.execute(
            update(OutboundDeliveryModel)
            .where(
                OutboundDeliveryModel.id == delivery_id,
                OutboundDeliveryModel.status == "pending",
                OutboundDeliveryModel.next_attempt_at <= now,
            )
            .values(next_attempt_at=now + CLAIM_SECONDS)
        )
        if not getattr(claimed, "rowcount", 0):
            return None
        row = await session.get(OutboundDeliveryModel, delivery_id)
        hook = await session.get(OutboundWebhookModel, row.webhook_id) if row else None
        if row is None or hook is None or not hook.enabled:
            return None
        delivery = {"event": row.event, "payload": row.payload, "attempts": row.attempts}
        return delivery, hook.url, CredentialCipher().decrypt(hook.secret_encrypted)


async def _record_attempt(
    db_mgr: Any, org_id: str, delivery_id: str, attempts: int, error: str
) -> str:
    status = "delivered" if not error else ("failed" if attempts >= MAX_ATTEMPTS else "pending")
    next_at = int(time.time()) + next_attempt_delay(attempts)
    if db_mgr is None:
        for delivery in _memory_deliveries:
            if delivery["id"] == delivery_id:
                delivery.update(
                    status=status, attempts=attempts, next_attempt_at=next_at, last_error=error
                )
        return status
    async with db_mgr.session(tenant_org_id=org_id) as session:
        row = await session.get(OutboundDeliveryModel, delivery_id)
        if row is not None:
            row.status, row.attempts, row.next_attempt_at, row.last_error = (
                status, attempts, next_at, error,
            )  # fmt: skip
    if status == "failed":
        logger.warning(
            "Outbound webhook delivery %s gave up after %d attempts: %s",
            delivery_id,
            attempts,
            error,
        )
    return status


def _switched_on(delivery: dict[str, Any]) -> bool:
    hook = _memory.get(delivery["org_id"], {}).get(str(delivery["webhook_id"]))
    return hook is not None and hook[0].enabled


async def retry_due(admin_db: Any, db_mgr: Any, limit: int = 100) -> int:
    """Send again the reports whose next attempt is due (the periodic sweeper). The due rows of
    every organization are listed on the schema-owner connection; each is sent in its tenant.
    One of a webhook that is switched off waits without taking a place from the others."""
    if admin_db is None:
        due = [
            (d["org_id"], d["id"])
            for d in _memory_deliveries
            if d["status"] == "pending"
            and d["attempts"] > 0
            and d["next_attempt_at"] <= time.time()
            and _switched_on(d)
        ][:limit]
    else:
        async with admin_db.session() as session:
            due = [
                (row.org_id, row.id)
                for row in (
                    await session.execute(
                        select(OutboundDeliveryModel)
                        .join(
                            OutboundWebhookModel,
                            OutboundWebhookModel.id == OutboundDeliveryModel.webhook_id,
                        )
                        .where(
                            OutboundDeliveryModel.status == "pending",
                            OutboundDeliveryModel.next_attempt_at <= int(time.time()),
                            OutboundWebhookModel.enabled.is_(True),
                        )
                        .order_by(OutboundDeliveryModel.next_attempt_at)
                        .limit(limit)
                    )
                ).scalars()
            ]
    for org_id, delivery_id in due:
        await attempt_delivery(db_mgr, org_id, delivery_id)
    return len(due)


def reset_memory() -> None:
    _memory.clear()
    _memory_deliveries.clear()


# Delivered and abandoned reports are kept this long for administrators to look at.
FINISHED_RETENTION_SECONDS = 7 * 24 * 3600


async def forget_finished(admin_db: Any) -> int:
    """Retention of delivered and failed reports, every organization's (schema owner)."""
    if admin_db is None:
        return 0
    cutoff = int(time.time()) - FINISHED_RETENTION_SECONDS
    async with admin_db.session() as session:
        result = await session.execute(
            delete(OutboundDeliveryModel).where(
                OutboundDeliveryModel.status != "pending",
                OutboundDeliveryModel.created_at < cutoff,
            )
        )
        return int(getattr(result, "rowcount", 0) or 0)
