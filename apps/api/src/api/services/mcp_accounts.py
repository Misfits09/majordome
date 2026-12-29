"""The account behind an MCP server's token: renewing it once, whoever asks.

A provider that rotates refresh tokens refuses a second use of one, and some revoke the whole
account for it. One renewal therefore runs at a time for an account: a lock in this process and,
on PostgreSQL, a row lock for the other replicas. Whoever comes second reads what the first stored.
"""

from __future__ import annotations

import asyncio
import time
import weakref
from typing import Any

from sqlalchemy import select

from api.db.models import McpMemberTokenModel, McpServerEntityModel
from api.services.mcp_engine import (
    OAUTH_TOKEN_KEYS,
    oauth_token_needs_refresh,
    refresh_oauth_tokens,
)
from api.services.mcp_member_tokens import McpMemberTokenStore

_locks: weakref.WeakValueDictionary[tuple[str, str, str], asyncio.Lock] = (
    weakref.WeakValueDictionary()
)


def account_lock(org_id: str, server_id: str, member: str | None) -> asyncio.Lock:
    """The lock under which an account's stored tokens are replaced."""
    key = (org_id, server_id, member or "")
    lock = _locks.get(key)
    if lock is None:
        _locks[key] = lock = asyncio.Lock()
    return lock


def token_of(auth: dict[str, Any]) -> str | None:
    """What tells one stored access token from another (encryption never repeats itself)."""
    return auth.get("access_token_enc") or auth.get("access_token")


def tokens_of(auth: dict[str, Any]) -> dict[str, Any]:
    return {key: auth[key] for key in OAUTH_TOKEN_KEYS if key in auth}


def with_tokens(auth: dict[str, Any], tokens: dict[str, Any]) -> dict[str, Any]:
    """``auth`` with exactly these tokens: none of the previous account's values stay."""
    kept = {key: value for key, value in auth.items() if key not in OAUTH_TOKEN_KEYS}
    return {**kept, **tokens}


def _outdated(auth: dict[str, Any], refused: str | None) -> bool:
    if refused is None:
        return oauth_token_needs_refresh(auth)
    return token_of(auth) == refused


async def renewed_account(
    db_mgr: Any,
    memory: dict[str, dict[str, Any]],
    org_id: str,
    server_id: str,
    member: str | None,
    *,
    refused: str | None = None,
) -> dict[str, Any] | None:
    """The server's auth with a current account, or ``None`` when it cannot be renewed.

    ``refused`` is the token the server refused (see ``token_of``): it is renewed only while it
    is still the stored one. Without it, only a token about to expire is renewed. ``member`` is
    set for a server where every member signs in.
    """
    async with account_lock(org_id, server_id, member):
        if db_mgr is None:
            return await _renew_in_memory(memory, org_id, server_id, member, refused)
        return await _renew_in_database(db_mgr, org_id, server_id, member, refused)


async def _renew_in_memory(
    memory: dict[str, dict[str, Any]],
    org_id: str,
    server_id: str,
    member: str | None,
    refused: str | None,
) -> dict[str, Any] | None:
    record = memory.get(server_id)
    if record is None or record.get("org_id") != org_id:
        return None
    auth = dict(record.get("encrypted_auth") or {})
    store = McpMemberTokenStore(None)
    if member:
        tokens = await store.get(org_id, server_id, member)
        if not tokens:
            return None
        auth = with_tokens(auth, tokens)
    if not _outdated(auth, refused):
        return auth
    if not await refresh_oauth_tokens(auth):
        return None
    if member:
        await store.put(org_id, server_id, member, tokens_of(auth))
    else:
        record["encrypted_auth"] = auth
        record["status"] = "connected"
    return auth


async def _renew_in_database(
    db_mgr: Any, org_id: str, server_id: str, member: str | None, refused: str | None
) -> dict[str, Any] | None:
    async with db_mgr.session(tenant_org_id=org_id) as session:
        query = select(McpServerEntityModel).where(
            McpServerEntityModel.id == server_id, McpServerEntityModel.org_id == org_id
        )
        entity = (
            await session.execute(query if member else query.with_for_update())
        ).scalar_one_or_none()
        if entity is None:
            return None
        auth = dict(entity.encrypted_auth or {})
        row = None
        if member:
            row = (
                await session.execute(
                    select(McpMemberTokenModel)
                    .where(
                        McpMemberTokenModel.server_id == server_id,
                        McpMemberTokenModel.user_id == member,
                    )
                    .with_for_update()
                )
            ).scalar_one_or_none()
            if row is None:
                return None
            auth = with_tokens(auth, dict(row.tokens))
        if not _outdated(auth, refused):
            return auth
        if not await refresh_oauth_tokens(auth):
            return None
        if row is not None:
            row.tokens = tokens_of(auth)
            row.updated_at = int(time.time())
        else:
            entity.encrypted_auth = auth
            entity.status = "connected"
        await session.commit()
        return auth
