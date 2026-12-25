"""What the person behind an open socket may do now, not when they connected.

A tab stays open for days, and access is withdrawn meanwhile: roles change, a session is no longer
shared, an API token is revoked.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable

from fastapi import HTTPException, WebSocket

from api.auth.api_tokens import API_TOKEN_SOURCES
from api.auth.context import RequestContext
from api.auth.identity import verify_api_token
from api.auth.roles import with_live_roles
from api.services.teams import bind_caller_teams
from specifications.interfaces.session import SessionRecord

logger = logging.getLogger(__name__)

# How long an open connection may outlive the access of the person it serves.
ACCESS_CHECK_SECONDS = 10.0


async def until_withdrawn(require_access: Callable[[], Awaitable[None]]) -> None:
    """Return once ``require_access`` raises ``HTTPException``.

    Most ways to lose access (a role, a team, an API token) tell the open connections nothing, so
    they ask.
    """
    while True:
        await asyncio.sleep(ACCESS_CHECK_SECONDS)
        try:
            await require_access()
        except HTTPException:
            return
        except Exception as err:
            # Not a refusal: a database restart must not end what the person is doing.
            logger.warning("Could not check access to an open connection: %s", err)


async def current_access(
    websocket: WebSocket, caller: RequestContext, token: str, session_id: str
) -> tuple[list[str], SessionRecord]:
    """The person's roles and the session's record (without history) as they stand now.

    Raises ``HTTPException`` when the person, their token or the session is gone. The caller's
    teams are bound too, so ``_check_session_access`` can follow.
    """
    state = websocket.app.state
    db_mgr = getattr(state, "db_manager", None)
    live: RequestContext | None
    if caller.source in API_TOKEN_SOURCES:
        live = await verify_api_token(websocket, db_mgr, token)
        if live is None:
            raise HTTPException(status_code=401, detail="The API token is no longer valid")
    else:
        live = await with_live_roles(caller, db_mgr)
    record = await state.session_store.get_session(session_id, include_history=False)
    if live is None or record is None or record.tenant_org_id != caller.org_id:
        raise HTTPException(status_code=404, detail="Session not found")
    await bind_caller_teams(db_mgr, caller.org_id, caller.user_id)
    return list(live.roles), record
