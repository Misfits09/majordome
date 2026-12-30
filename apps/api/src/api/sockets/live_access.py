"""What the person behind an open socket may do now, not when they connected.

A tab stays open for days, and access is withdrawn meanwhile: roles change, a session is no longer
shared, an API token is revoked.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable

from fastapi import HTTPException, WebSocket

from api.auth.access import _check_session_access
from api.auth.api_tokens import API_TOKEN_SOURCES
from api.auth.context import RequestContext
from api.auth.identity import verify_api_token
from api.auth.roles import can_write, with_live_roles
from api.services.teams import bind_caller_teams
from specifications.interfaces.session import SessionRecord, restriction_of

logger = logging.getLogger(__name__)

# How long an open connection may outlive the access of the person it serves.
ACCESS_CHECK_SECONDS = 10.0


SIGN_IN_NEEDED = "Unauthorized: authentication required"
SESSION_NOT_FOUND = "Session not found"
ACCESS_DENIED = "Forbidden: Access to session denied"


async def refuse(websocket: WebSocket, reason: str) -> None:
    """Turn a connection down so that a browser hears why: one closed before it is accepted is
    reported to the page as a lost connection (1006), which it would retry for ever."""
    await websocket.accept()
    await websocket.close(code=1008, reason=reason)


def refusal_reason(err: HTTPException) -> str:
    """What the page is told, by how access was lost."""
    return {401: SIGN_IN_NEEDED, 404: SESSION_NOT_FOUND}.get(err.status_code, ACCESS_DENIED)


def read_only_reason(record: SessionRecord, user_id: str, roles: list[str]) -> str | None:
    """Why this reader cannot write in the session, in words for them; ``None`` when they can."""
    try:
        _check_session_access(record, user_id, roles, require_write=True)
    except HTTPException:
        restriction = restriction_of(record.metadata)
        if restriction is not None and restriction.running:
            return "This run works with its caller's credentials, so nobody writes in it until it ends."
        if not can_write(roles):
            return "Your role in this organization is read-only: you can follow this conversation, not write in it."
        return "You can read this conversation, not write in it."
    return None


async def until_withdrawn(require_access: Callable[[], Awaitable[None]]) -> str:
    """Return, once ``require_access`` raises ``HTTPException``, what to tell the person.

    Most ways to lose access (a role, a team, an API token) tell the open connections nothing, so
    they ask.
    """
    while True:
        await asyncio.sleep(ACCESS_CHECK_SECONDS)
        try:
            await require_access()
        except HTTPException as err:
            return refusal_reason(err)
        except Exception as err:
            # Not a refusal: a database restart must not end what the person is doing.
            logger.warning("Could not check access to an open connection: %s", err)


async def current_roles(websocket: WebSocket, caller: RequestContext, token: str) -> list[str]:
    """The person's roles as they stand now; their teams are bound too, for this task.

    Raises ``HTTPException`` when the person has no access any more, or their token is gone.
    """
    db_mgr = getattr(websocket.app.state, "db_manager", None)
    if caller.source in API_TOKEN_SOURCES:
        live = await verify_api_token(websocket, db_mgr, token)
    else:
        live = await with_live_roles(caller, db_mgr)
    if live is None:
        raise HTTPException(status_code=401, detail="Your access has ended")
    await bind_caller_teams(db_mgr, caller.org_id, caller.user_id)
    return list(live.roles)


async def current_access(
    websocket: WebSocket, caller: RequestContext, token: str, session_id: str
) -> tuple[list[str], SessionRecord]:
    """The person's roles and the session's record (without history) as they stand now.

    Raises ``HTTPException`` when the person, their token or the session is gone. The caller's
    teams are bound too, so ``_check_session_access`` can follow.
    """
    roles = await current_roles(websocket, caller, token)
    store = websocket.app.state.session_store
    record = await store.get_session(session_id, include_history=False)
    if record is None or record.tenant_org_id != caller.org_id:
        raise HTTPException(status_code=404, detail="Session not found")
    return roles, record
