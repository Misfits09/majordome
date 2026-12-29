"""The organization's outbound webhooks (administrators): signed reports of every turn and pull
request outcome, whatever started it. What starts work on its own is a mission (``missions.py``)."""

from __future__ import annotations

from dataclasses import asdict
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field

from api.auth.access import _require_admin
from api.services import outbound_webhooks
from api.services.audit import AuditService
from api.services.outbound_webhooks import OutboundWebhookError
from specifications.interfaces.automation import OutboundWebhook

router = APIRouter(prefix="/v1", tags=["Automation"])


class WebhookBody(BaseModel):
    url: str = Field(..., min_length=9, max_length=2000)
    events: list[str] = Field(..., min_length=1)
    description: str = Field(default="", max_length=255)


class WebhookView(BaseModel):
    id: str
    url: str
    events: list[str]
    description: str
    enabled: bool
    secret_fingerprint: str


class CreatedWebhookView(WebhookView):
    # Shown once: store it to check the ``X-Majordome-Signature`` of each report.
    secret: str


class WebhookList(BaseModel):
    webhooks: list[WebhookView]


class WebhookChange(BaseModel):
    """What is left out stays as it is."""

    url: str | None = Field(default=None, min_length=9, max_length=2000)
    events: list[str] | None = Field(default=None, min_length=1)
    description: str | None = Field(default=None, max_length=255)
    enabled: bool | None = None


class DeliveryView(BaseModel):
    id: str
    event: str
    # pending, delivered, or failed once the last attempt is spent.
    status: str
    attempts: int
    last_error: str
    created_at: int


class DeliveryList(BaseModel):
    deliveries: list[DeliveryView]


async def _audit(
    request: Request, org_id: str, actor: str, event: str, details: dict[str, Any]
) -> None:
    audit = getattr(request.app.state, "audit_service", None)
    if isinstance(audit, AuditService):
        await audit.record(event, org_id=org_id, actor_user_id=actor, metadata=details)


def _webhook_view(hook: OutboundWebhook) -> WebhookView:
    return WebhookView(
        id=hook.id,
        url=hook.url,
        events=list(hook.events),
        description=hook.description,
        enabled=hook.enabled,
        secret_fingerprint=hook.secret_fingerprint,
    )


@router.get("/admin/webhooks", response_model=WebhookList)
async def get_webhooks(request: Request) -> WebhookList:
    """The organization's outbound webhooks."""
    org_id, _, _ = _require_admin(request)
    hooks = await outbound_webhooks.list_webhooks(
        getattr(request.app.state, "db_manager", None), org_id
    )
    return WebhookList(webhooks=[_webhook_view(h) for h in hooks])


@router.post("/admin/webhooks", response_model=CreatedWebhookView, status_code=201)
async def create_webhook(body: WebhookBody, request: Request) -> CreatedWebhookView:
    """Add an outbound webhook; its signing secret is returned once."""
    org_id, user_id, _ = _require_admin(request)
    try:
        created = await outbound_webhooks.create_webhook(
            getattr(request.app.state, "db_manager", None),
            org_id,
            body.url,
            body.events,
            body.description,
        )
    except OutboundWebhookError as err:
        raise HTTPException(status_code=422, detail=str(err)) from err
    await _audit(
        request,
        org_id,
        user_id,
        "webhook.created",
        {"webhook_id": created.webhook.id, "url": created.webhook.url},
    )
    return CreatedWebhookView(**_webhook_view(created.webhook).model_dump(), secret=created.secret)


@router.delete("/admin/webhooks/{webhook_id}", status_code=204)
async def remove_webhook(webhook_id: str, request: Request) -> None:
    """Delete an outbound webhook (its queued reports go with it)."""
    org_id, user_id, _ = _require_admin(request)
    if not await outbound_webhooks.delete_webhook(
        getattr(request.app.state, "db_manager", None), org_id, webhook_id
    ):
        raise HTTPException(status_code=404, detail="Webhook not found")
    await _audit(request, org_id, user_id, "webhook.deleted", {"webhook_id": webhook_id})


def _found[T](value: T | None, what: str = "Webhook") -> T:
    if value is None:
        raise HTTPException(status_code=404, detail=f"{what} not found")
    return value


@router.patch("/admin/webhooks/{webhook_id}", response_model=WebhookView)
async def change_webhook(webhook_id: str, body: WebhookChange, request: Request) -> WebhookView:
    """Change an outbound webhook's address, events or description, or switch it on or off."""
    org_id, user_id, _ = _require_admin(request)
    changes = body.model_dump(exclude_none=True)
    try:
        changed = await outbound_webhooks.update_webhook(
            getattr(request.app.state, "db_manager", None), org_id, webhook_id, **changes
        )
    except OutboundWebhookError as err:
        raise HTTPException(status_code=422, detail=str(err)) from err
    hook = _found(changed)
    await _audit(
        request,
        org_id,
        user_id,
        "webhook.updated",
        {"webhook_id": webhook_id, "url": hook.url, "changed": sorted(changes)},
    )
    return _webhook_view(hook)


@router.post("/admin/webhooks/{webhook_id}/secret", response_model=CreatedWebhookView)
async def rotate_webhook_secret(webhook_id: str, request: Request) -> CreatedWebhookView:
    """Replace the signing secret; the new one is returned once and signs everything from now."""
    org_id, user_id, _ = _require_admin(request)
    rotated = _found(
        await outbound_webhooks.rotate_secret(
            getattr(request.app.state, "db_manager", None), org_id, webhook_id
        )
    )
    await _audit(request, org_id, user_id, "webhook.secret_rotated", {"webhook_id": webhook_id})
    return CreatedWebhookView(**_webhook_view(rotated.webhook).model_dump(), secret=rotated.secret)


@router.post("/admin/webhooks/{webhook_id}/test", response_model=DeliveryView)
async def test_webhook(webhook_id: str, request: Request) -> DeliveryView:
    """Send a ``webhook.test`` report now; the answer says whether it arrived."""
    org_id, user_id, _ = _require_admin(request)
    try:
        sent = await outbound_webhooks.send_test(
            getattr(request.app.state, "db_manager", None), org_id, webhook_id
        )
    except OutboundWebhookError as err:
        raise HTTPException(status_code=409, detail=str(err)) from err
    delivery = _found(sent)
    await _audit(request, org_id, user_id, "webhook.tested", {"webhook_id": webhook_id})
    return DeliveryView(**asdict(delivery))


@router.get("/admin/webhooks/{webhook_id}/deliveries", response_model=DeliveryList)
async def get_webhook_deliveries(webhook_id: str, request: Request) -> DeliveryList:
    """The webhook's latest reports and what became of them, newest first (kept for a week)."""
    org_id, _, _ = _require_admin(request)
    db_mgr = getattr(request.app.state, "db_manager", None)
    _found(await outbound_webhooks.find_webhook(db_mgr, org_id, webhook_id))
    listed = await outbound_webhooks.list_deliveries(db_mgr, org_id, webhook_id)
    return DeliveryList(deliveries=[DeliveryView(**asdict(d)) for d in listed])


@router.post(
    "/admin/webhooks/{webhook_id}/deliveries/{delivery_id}/resend", response_model=DeliveryView
)
async def resend_webhook_delivery(
    webhook_id: str, delivery_id: str, request: Request
) -> DeliveryView:
    """Send a delivered or failed report again, under the same delivery id."""
    org_id, user_id, _ = _require_admin(request)
    try:
        sent = await outbound_webhooks.resend(
            getattr(request.app.state, "db_manager", None), org_id, webhook_id, delivery_id
        )
    except OutboundWebhookError as err:
        raise HTTPException(status_code=409, detail=str(err)) from err
    delivery = _found(sent, "Delivery")
    await _audit(
        request,
        org_id,
        user_id,
        "webhook.delivery_resent",
        {"webhook_id": webhook_id, "delivery_id": delivery_id},
    )
    return DeliveryView(**asdict(delivery))
