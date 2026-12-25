"""An organization's webhook secret (administrators)."""

from __future__ import annotations

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field

from api.auth.access import _require_admin
from api.services.audit import AuditService
from api.services.webhook_secrets import webhook_secret_store

router = APIRouter(prefix="/admin/webhook-secret", tags=["GitHub Webhooks"])

_KINDS = ("github", "gitlab", "bitbucket", "jira", "linear")


class WebhookSettings(BaseModel):
    configured: bool = Field(..., description="Whether the organization has its own secret")
    fingerprint: str = Field(default="", description="A preview of the secret, never the secret")
    created_at: int | None = None
    paths: dict[str, str] = Field(
        ..., description="Where each forge or tracker posts, after the deployment's address"
    )


class NewWebhookSecret(WebhookSettings):
    secret: str = Field(..., description="Shown once: give it to the forge or tracker")


async def _settings(request: Request, org_id: str) -> WebhookSettings:
    info = await webhook_secret_store(request.app).info(org_id)
    return WebhookSettings(
        configured=info is not None,
        fingerprint=info.fingerprint if info else "",
        created_at=info.created_at if info else None,
        paths={kind: f"/v1/webhooks/{kind}/{org_id}" for kind in _KINDS},
    )


async def _audit(request: Request, org_id: str, actor: str, summary: str) -> None:
    await AuditService(getattr(request.app.state, "db_manager", None)).record(
        "credential_change", org_id=org_id, actor_user_id=actor, result_summary=summary
    )


@router.get("", response_model=WebhookSettings)
async def get_webhook_settings(request: Request) -> WebhookSettings:
    """Whether the organization has its own webhook secret, and the addresses that use it."""
    org_id, _, _ = _require_admin(request)
    return await _settings(request, org_id)


@router.post("", response_model=NewWebhookSecret)
async def create_webhook_secret(request: Request) -> NewWebhookSecret:
    """Make the organization's webhook secret, or replace it. It is returned once. From then on
    the deployment's shared secrets no longer open this organization."""
    org_id, admin_id, _ = _require_admin(request)
    secret = await webhook_secret_store(request.app).rotate(org_id, admin_id)
    await _audit(request, org_id, admin_id, "set the organization's webhook secret")
    return NewWebhookSecret(**(await _settings(request, org_id)).model_dump(), secret=secret)


@router.delete("")
async def delete_webhook_secret(request: Request) -> dict[str, bool]:
    """Remove the organization's webhook secret: its own addresses stop answering."""
    org_id, admin_id, _ = _require_admin(request)
    if not await webhook_secret_store(request.app).delete(org_id):
        raise HTTPException(status_code=404, detail="No webhook secret is set.")
    await _audit(request, org_id, admin_id, "removed the organization's webhook secret")
    return {"deleted": True}
