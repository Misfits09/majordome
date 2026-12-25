"""Which organization a webhook delivery may act in.

Each organization has its own secret, and its forges and trackers post to an address that names
it (``/webhooks/<kind>/<org>``): nothing but that secret opens it. The deployment-wide secrets
(``GITLAB_WEBHOOK_SECRET`` and the like) remain for a deployment with one organization. With
several they no longer open an organization the caller chooses (``?org=``), and they never open
one that has a secret of its own. The one exception is the GitHub App's secret, which opens the
organization a delivery's installation is mapped to (``routers/webhooks.py``).
"""

from __future__ import annotations

import os
import secrets
import time
from dataclasses import dataclass
from typing import Any

from config_engine.crypto import CredentialCipher
from fastapi import FastAPI, HTTPException
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from api.db.models import OrganizationModel, UserModel, WebhookSecretModel
from api.db.store import ensure_tenant_identity

# Every deployment has it, used or not (``bootstrap/persistence.py``).
_STARTUP_ORG = "default_org"
# Restores ``?org=`` with the deployment's secret on a deployment with several organizations.
ANY_ORG_ENV = "MAJORDOME_WEBHOOK_SHARED_SECRET_ANY_ORG"


@dataclass(frozen=True)
class WebhookSecretInfo:
    fingerprint: str
    created_at: int


# Without a database (development and tests): the sealed secrets.
_memory: dict[str, tuple[str, WebhookSecretInfo]] = {}


class WebhookSecretStore:
    def __init__(self, db_mgr: Any) -> None:
        self._db = db_mgr if getattr(db_mgr, "session_factory", None) is not None else None
        self._cipher = CredentialCipher()

    async def _row(self, org_id: str) -> tuple[str, WebhookSecretInfo] | None:
        if self._db is None:
            return _memory.get(org_id)
        async with self._db.session(tenant_org_id=org_id) as session:
            row = await session.get(WebhookSecretModel, org_id)
            if row is None:
                return None
            return row.encrypted_secret, WebhookSecretInfo(row.fingerprint, row.created_at)

    async def secret(self, org_id: str) -> str | None:
        row = await self._row(org_id)
        return self._cipher.decrypt(row[0]) if row else None

    async def info(self, org_id: str) -> WebhookSecretInfo | None:
        row = await self._row(org_id)
        return row[1] if row else None

    async def rotate(self, org_id: str, actor_user_id: str) -> str:
        """Make and keep a new secret; returns it, the only time it can be read."""
        secret = secrets.token_urlsafe(32)
        sealed = self._cipher.encrypt(secret)
        info = WebhookSecretInfo(CredentialCipher.fingerprint(secret), int(time.time()))
        if self._db is None:
            _memory[org_id] = (sealed, info)
            return secret
        async with self._db.session(tenant_org_id=org_id) as session:
            await ensure_tenant_identity(session, org_id, actor_user_id)
            await session.merge(
                WebhookSecretModel(
                    org_id=org_id,
                    encrypted_secret=sealed,
                    fingerprint=info.fingerprint,
                    created_at=info.created_at,
                )
            )
        return secret

    async def delete(self, org_id: str) -> bool:
        if self._db is None:
            return _memory.pop(org_id, None) is not None
        async with self._db.session(tenant_org_id=org_id) as session:
            row = await session.get(WebhookSecretModel, org_id)
            if row is None:
                return False
            await session.delete(row)
            return True


def webhook_secret_store(app: FastAPI) -> WebhookSecretStore:
    return WebhookSecretStore(getattr(app.state, "db_manager", None))


async def has_other_organizations(session: AsyncSession, org_id: str) -> bool:
    peopled = select(UserModel.id).where(UserModel.org_id == OrganizationModel.id).exists()
    other = select(OrganizationModel.id).where(
        OrganizationModel.id != org_id,
        or_(OrganizationModel.id != _STARTUP_ORG, peopled),
    )
    return (await session.execute(other.limit(1))).first() is not None


async def _is_shared(app: FastAPI, org_id: str) -> bool:
    db_mgr = getattr(app.state, "db_manager", None)
    if getattr(db_mgr, "session_factory", None) is None:
        return True  # nothing to tell from (in-memory development): assume so
    async with db_mgr.session() as session:  # type: ignore[union-attr]
        return await has_other_organizations(session, org_id)


def _any_org_allowed() -> bool:
    return os.getenv(ANY_ORG_ENV, "").strip().lower() in ("1", "true", "yes")


async def check_shared_secret(app: FastAPI, org_id: str, default_org: str) -> None:
    """Refuse (403) a delivery signed with the deployment's secret that may not act in
    ``org_id``. Call it only once the signature has been verified."""
    if await webhook_secret_store(app).info(org_id) is not None:
        reason = "This organization has its own webhook secret"
    elif org_id != default_org and not _any_org_allowed() and await _is_shared(app, org_id):
        reason = "With several organizations, the deployment's secret cannot choose one"
    else:
        return
    raise HTTPException(
        status_code=403,
        detail=f"{reason}: send to /v1/webhooks/<kind>/{org_id} with the organization's secret.",
    )
