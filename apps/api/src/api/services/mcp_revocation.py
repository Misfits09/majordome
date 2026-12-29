"""Telling an authorization server that an account is no longer used (RFC 7009)."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Sequence
from typing import Any
from urllib.parse import urlsplit

import httpx2
from agent_core.tools.safe_http import pin_public, resolve_public_target
from config_engine.crypto import CredentialCipher

from api.services.bounded_http import read_bounded

logger = logging.getLogger(__name__)

TIMEOUT_SECONDS = 10.0
# Whoever dropped the account waits for this, however many members had connected one.
DEADLINE_SECONDS = 30.0
_AT_ONCE = 8
# These revoke the person's whole consent for the client, so the tokens that replace the
# revoked ones would die with them.
_REVOKES_THE_CONSENT = frozenset({"oauth2.googleapis.com", "accounts.google.com"})
_SEALED_TOKENS = ("refresh_token_enc", "access_token_enc")


def spares_replacements(auth: dict[str, Any]) -> bool:
    """Whether revoking a replaced account leaves the one that replaces it alive."""
    host = urlsplit(str(auth.get("oauth_revocation_url") or "")).hostname
    return host not in _REVOKES_THE_CONSENT


async def _post(url: str, payload: dict[str, str]) -> None:
    await resolve_public_target(url)
    async with pin_public(httpx2.AsyncClient(timeout=TIMEOUT_SECONDS)) as client:
        response = await read_bounded(client, client.build_request("POST", url, data=payload))
    if response.status_code != 200:
        logger.warning("An MCP account was not revoked: HTTP %d", response.status_code)


async def revoke(
    auth: dict[str, Any], accounts: Sequence[dict[str, Any]], cipher: CredentialCipher
) -> None:
    """Revoke the tokens of ``accounts`` at the server ``auth`` signed them in with.

    Best effort: a provider that cannot be reached never stops what dropped the account.
    """
    url = str(auth.get("oauth_revocation_url") or "")
    client = {"client_id": str(auth.get("oauth_client_id") or "")}
    if not url:
        return
    limit = asyncio.Semaphore(_AT_ONCE)

    async def one(sealed: str, hint: str) -> None:
        async with limit:
            try:
                payload = {**client, "token": cipher.decrypt(sealed), "token_type_hint": hint}
                if secret := auth.get("oauth_client_secret"):
                    payload["client_secret"] = cipher.decrypt(secret)
                await _post(url, payload)
            except Exception as err:
                # The error of a request can quote what was sent: only its type is logged.
                logger.warning("An MCP account was not revoked: %s", type(err).__name__)

    jobs = [
        one(account[f"{kind}_enc"], kind)
        for account in accounts
        for kind in ("refresh_token", "access_token")
        if account.get(f"{kind}_enc")
    ]
    try:
        async with asyncio.timeout(DEADLINE_SECONDS):
            await asyncio.gather(*jobs)
    except TimeoutError:
        logger.warning("Revoking MCP accounts took too long: some may still be valid")


async def revoke_replaced(
    auth: dict[str, Any],
    old: dict[str, Any],
    new: dict[str, Any],
    cipher: CredentialCipher,
) -> None:
    """Revoke the account a new sign-in took the place of, sparing what the two share."""
    if not spares_replacements(auth):
        return
    kept = {cipher.decrypt(new[key]) for key in _SEALED_TOKENS if new.get(key)}
    gone = {
        key: old[key]
        for key in _SEALED_TOKENS
        if old.get(key) and cipher.decrypt(old[key]) not in kept
    }
    await revoke(auth, [gone], cipher)
