"""One live connection to a member's session list: where each conversation they can see stands."""

from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import Any

from fastapi import HTTPException, WebSocket, WebSocketDisconnect

from api.auth.access import _check_session_access
from api.auth.context import RequestContext
from api.auth.identity import (
    attach_api_token_identity,
    resolve_identity,
    resolve_token_identity,
)
from api.auth.roles import with_live_roles
from api.db.session import current_tenant_org_id
from api.services.metrics import websocket_connection_closed, websocket_connection_opened
from api.services.open_pages import keep_page_open
from api.services.teams import bind_caller_teams
from api.sockets.live_access import (
    ACCESS_CHECK_SECONDS,
    SIGN_IN_NEEDED,
    current_roles,
    refuse,
    until_withdrawn,
)
from api.sockets.session_socket import FELL_BEHIND_CODE
from api.sockets.shared_reads import shared_session_reads
from specifications.interfaces.events import (
    EventBusProtocol,
    EventType,
    SessionEvent,
    SubscriberQueue,
    organization_channel,
)

logger = logging.getLogger(__name__)


class SidebarSocket:
    """Relays the ``session_updated`` events of the member's organization they may see.

    The organization's topic carries every session's updates; whether this member may see one is
    decided per event against the session as stored now, by the same rule as opening it, so a
    conversation unshared a moment ago is not reported. The client lists its sessions again when
    the socket opens (``ready``), which covers whatever happened while it was not connected.
    """

    def __init__(self, websocket: WebSocket, token: str = "") -> None:
        self._ws = websocket
        self._token = token
        state = websocket.app.state
        self._reads = shared_session_reads(state)
        self._event_bus: EventBusProtocol = state.event_bus
        self._db = getattr(state, "db_manager", None)
        self._caller: RequestContext | None = None
        self._user_id = ""
        self._org_id = ""
        self._roles: list[str] = []
        self._roles_read_at = 0.0

    async def serve(self) -> None:
        if not await self._authorise():
            return
        await self._ws.accept()
        websocket_connection_opened()
        try:
            if getattr(self._ws.app.state, "draining", False):
                await self._ws.send_json({"type": "draining"})
                await self._ws.close(code=1001, reason="server draining")
                return
            channel = organization_channel(self._org_id)
            await self._event_bus.attach(channel)
            queue, close_queue = self._event_bus.open_queue(channel)
            tasks = [
                asyncio.create_task(work)
                for work in (
                    self._relay(queue),
                    self._guard(),
                    keep_page_open(self._db, self._caller),
                )
            ]
            try:
                await self._ws.send_json({"type": "ready"})
                await self._receive_frames()
            except WebSocketDisconnect:
                logger.debug("Sidebar socket closed for %s", self._user_id)
            finally:
                close_queue()
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
        finally:
            websocket_connection_closed()

    async def _authorise(self) -> bool:
        # The same resolver as the session socket: cookie, bearer header or the `token` query
        # parameter browsers use because WebSockets cannot set headers.
        await attach_api_token_identity(self._ws, self._db, self._token)
        caller = resolve_identity(self._ws) or resolve_token_identity(self._token)
        if caller is not None:
            caller = await with_live_roles(caller, self._db)
        if caller is None:
            await refuse(self._ws, SIGN_IN_NEEDED)
            return False
        # The tenant middleware does not run for WebSockets: without this, row-level security
        # hides every session from the access check.
        current_tenant_org_id.set(caller.org_id)
        await bind_caller_teams(self._db, caller.org_id, caller.user_id)
        self._caller = caller
        self._user_id = caller.user_id
        self._org_id = caller.org_id
        self._roles = list(caller.roles)
        self._roles_read_at = time.monotonic()
        return True

    async def _read_access(self) -> None:
        """The member's roles, and for the calling task their teams, as they stand now."""
        if self._caller is None:
            raise HTTPException(status_code=401, detail="Sign in first")
        self._roles = await current_roles(self._ws, self._caller, self._token)

    async def _guard(self) -> None:
        """Close the connection once its member has no access, updates or not."""
        reason = await until_withdrawn(self._read_access)
        await self._ws.close(code=1008, reason=reason)

    async def _relay(self, queue: SubscriberQueue) -> None:
        while True:
            event = await queue.get()
            if queue.overflowed:
                # Updates were lost: the sidebar reconnects and reads the list again.
                await self._ws.close(code=FELL_BEHIND_CODE, reason="fell behind")
                return
            if event.event_type is not EventType.SESSION_UPDATED:
                continue
            try:
                if await self._may_see(event):
                    await self._ws.send_json(_update_frame(event))
            except WebSocketDisconnect:
                return
            except HTTPException:
                continue  # ``_guard`` closes the connection.
            except Exception:
                logger.exception("Could not relay a session update to a sidebar")

    async def _may_see(self, event: SessionEvent) -> bool:
        session_id = str(event.payload.get("session_id") or "")
        if not session_id:
            return False
        if time.monotonic() - self._roles_read_at > ACCESS_CHECK_SECONDS:
            await self._read_access()
            self._roles_read_at = time.monotonic()
        record = await self._reads.session_of(event, session_id, self._org_id)
        if record is None or record.tenant_org_id != self._org_id:
            return False
        try:
            _check_session_access(record, self._user_id, self._roles)
        except HTTPException:
            return False
        return True

    async def _receive_frames(self) -> None:
        while True:
            try:
                data = json.loads(await self._ws.receive_text())
            except WebSocketDisconnect:
                raise
            except Exception:
                continue
            if isinstance(data, dict) and data.get("type") == "ping":
                await self._ws.send_json({"type": "pong"})


def _update_frame(event: SessionEvent) -> dict[str, Any]:
    return {
        "event_type": event.event_type.value,
        "session_id": event.payload.get("session_id"),
        "payload": event.payload,
        "timestamp_ms": event.timestamp_ms,
    }
