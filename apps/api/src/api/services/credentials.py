"""Encrypted credential management service storing and resolving user-level OAuth/PAT tokens."""

import logging
import time
import uuid
from dataclasses import dataclass
from typing import Any

from config_engine.crypto import CredentialCipher
from config_engine.exceptions import CredentialDecryptionError
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from api.auth.roles import MEMBER
from api.db.models import OrganizationModel, UserCredentialModel, UserModel
from api.db.session import DatabaseSessionManager
from api.services.memberships import ensure_membership

logger = logging.getLogger(__name__)

# Without a database (development and tests): (org, user, provider) -> the sealed credential.
# Per organization, as the table is: a person who belongs to several keeps them apart.
_in_memory_credentials: dict[tuple[str, str, str], dict[str, Any]] = {}


def encrypt_secret(plaintext: str) -> str:
    """Seal a member's secret for storage."""
    return CredentialCipher().encrypt(plaintext) if plaintext else ""


def decrypt_secret(ciphertext: str) -> str:
    """Open a sealed secret, raising ValueError on corruption or key mismatch."""
    if not ciphertext:
        return ""
    try:
        return CredentialCipher().decrypt(ciphertext)
    except CredentialDecryptionError as err:
        raise ValueError(
            "Failed to decrypt secret: invalid token or encryption key mismatch"
        ) from err


@dataclass
class UserCredentialData:
    """Decrypted user credential data object."""

    user_id: str
    org_id: str
    provider: str
    secret: str
    metadata: dict[str, Any]
    created_at: int
    updated_at: int


async def store_user_credential(
    db_mgr: DatabaseSessionManager | None,
    user_id: str,
    org_id: str,
    provider: str,
    secret: str,
    metadata: dict[str, Any] | None = None,
) -> UserCredentialData:
    """Seal and store a member's credential; an error of the database reaches the caller."""
    now = int(time.time())
    meta = metadata or {}
    encrypted = encrypt_secret(secret)

    if db_mgr and db_mgr.session_factory:
        async with db_mgr.session(tenant_org_id=org_id) as session:
            # Ensure parent organization exists
            org = await session.get(OrganizationModel, org_id)
            if not org:
                org = OrganizationModel(
                    id=org_id,
                    name=org_id.replace("_", " ").title(),
                    slug=org_id.replace("_", "-").lower(),
                )
                session.add(org)
                await session.flush()

            # Ensure parent user exists to satisfy foreign key constraint
            user = await session.get(UserModel, user_id)
            if not user:
                user_login = meta.get("login") or meta.get("username") or user_id
                user_email = meta.get("email") or f"{user_id}@{org_id}.internal"
                user = UserModel(
                    id=user_id,
                    org_id=org_id,
                    email=user_email,
                    name=user_login,
                    role=MEMBER,
                )
                session.add(user)
                await session.flush()
                await ensure_membership(session, user_id, org_id, MEMBER)

            await _save(
                session,
                UserCredentialModel(
                    id=f"ucred_{uuid.uuid4().hex[:12]}",
                    user_id=user_id,
                    org_id=org_id,
                    provider=provider,
                    encrypted_secret=encrypted,
                    metadata_json=meta,
                    created_at=now,
                    updated_at=now,
                ),
            )
    else:
        _in_memory_credentials[(org_id, user_id, provider)] = {
            "user_id": user_id,
            "org_id": org_id,
            "provider": provider,
            "encrypted_secret": encrypted,
            "metadata_json": meta,
            "created_at": now,
            "updated_at": now,
        }

    return UserCredentialData(
        user_id=user_id,
        org_id=org_id,
        provider=provider,
        secret=secret,
        metadata=meta,
        created_at=now,
        updated_at=now,
    )


async def get_user_credential(
    db_mgr: DatabaseSessionManager | None,
    user_id: str,
    provider: str,
    org_id: str = "default_org",
) -> UserCredentialData | None:
    """A member's stored credential; ``None`` when there is none or it cannot be opened."""
    if db_mgr and db_mgr.session_factory:
        async with db_mgr.session(tenant_org_id=org_id) as session:
            record = await _stored(session, org_id, user_id, provider)
            if record is None:
                return None
            sealed: dict[str, Any] = {
                "user_id": record.user_id,
                "org_id": record.org_id,
                "provider": record.provider,
                "encrypted_secret": record.encrypted_secret,
                "metadata_json": record.metadata_json or {},
                "created_at": record.created_at,
                "updated_at": record.updated_at,
            }
    elif (cached := _in_memory_credentials.get((org_id, user_id, provider))) is not None:
        sealed = cached
    else:
        return None
    try:
        secret = decrypt_secret(sealed["encrypted_secret"])
    except ValueError:
        # Sealed with another master key: the person links the account again.
        logger.warning("The %s credential of %s cannot be decrypted", provider, user_id)
        return None
    return UserCredentialData(
        user_id=sealed["user_id"],
        org_id=sealed["org_id"],
        provider=sealed["provider"],
        secret=secret,
        metadata=sealed["metadata_json"],
        created_at=sealed["created_at"],
        updated_at=sealed["updated_at"],
    )


async def _save(session: AsyncSession, new: UserCredentialModel) -> None:
    """Insert the credential, or replace the one there; two saves at once leave one of them."""
    owner = new.org_id, new.user_id, new.provider
    values = {
        "encrypted_secret": new.encrypted_secret,
        "metadata_json": new.metadata_json,
        "updated_at": new.updated_at,
    }
    if (record := await _stored(session, *owner)) is None:
        try:
            async with session.begin_nested():
                session.add(new)
            return
        except IntegrityError:
            if (record := await _stored(session, *owner)) is None:
                raise
    for name, value in values.items():
        setattr(record, name, value)


async def _stored(
    session: AsyncSession, org_id: str, user_id: str, provider: str
) -> UserCredentialModel | None:
    found = await session.execute(
        select(UserCredentialModel).where(
            UserCredentialModel.org_id == org_id,
            UserCredentialModel.user_id == user_id,
            UserCredentialModel.provider == provider,
        )
    )
    return found.scalar_one_or_none()


async def stored_credentials(
    db_mgr: DatabaseSessionManager | None, user_id: str, org_id: str
) -> list[tuple[str, str]]:
    """(provider, sealed secret) of each credential of a member: sealed anew at each save, so
    this tells whether any changed."""
    if db_mgr and db_mgr.session_factory:
        async with db_mgr.session(tenant_org_id=org_id) as session:
            rows = await session.execute(
                select(UserCredentialModel.provider, UserCredentialModel.encrypted_secret).where(
                    UserCredentialModel.org_id == org_id,
                    UserCredentialModel.user_id == user_id,
                )
            )
            return sorted((provider, sealed) for provider, sealed in rows.all())
    return sorted(
        (provider, entry["encrypted_secret"])
        for (org, user, provider), entry in _in_memory_credentials.items()
        if (org, user) == (org_id, user_id)
    )


async def delete_user_credential(
    db_mgr: DatabaseSessionManager | None,
    user_id: str,
    provider: str,
    org_id: str = "default_org",
) -> bool:
    """Remove a member's credential; an error of the database reaches the caller."""
    if not (db_mgr and db_mgr.session_factory):
        return _in_memory_credentials.pop((org_id, user_id, provider), None) is not None
    async with db_mgr.session(tenant_org_id=org_id) as session:
        record = await _stored(session, org_id, user_id, provider)
        if record is None:
            return False
        await session.delete(record)
    return True
