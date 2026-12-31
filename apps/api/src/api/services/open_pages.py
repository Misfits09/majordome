"""Who has the cockpit open, on any replica.

Every live connection of a page says so again and again while it lasts. Nothing is written when it
ends: a page reloaded, a replica restarted or a connection cut look the same, and the person is
away only once no page has said anything for ``GONE_AFTER_SECONDS``.
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

from sqlalchemy import delete, func
from sqlalchemy.dialects.postgresql import insert

from api.auth.api_tokens import API_TOKEN_SOURCES
from api.auth.context import RequestContext
from api.db.models import OpenPageModel

logger = logging.getLogger(__name__)

HEARTBEAT_SECONDS = 20.0
GONE_AFTER_SECONDS = 60
_FORGET_AFTER_SECONDS = 24 * 3600
# Several tabs of one person share a beat.
_SHARED_BEAT_SECONDS = HEARTBEAT_SECONDS / 2
_beats: dict[tuple[int, str, str], float] = {}
_MAX_BEATS = 10_000


async def keep_page_open(db_mgr: Any, caller: RequestContext | None) -> None:
    """Say, for as long as this runs, that the person has a page open. A program that follows a
    session with an API token is not a page."""
    if db_mgr is None or caller is None or caller.source in API_TOKEN_SOURCES:
        return
    while True:
        try:
            await _beat(db_mgr, caller.org_id, caller.user_id)
        except Exception as err:
            logger.warning("Could not note that a page is open: %s", err)
        await asyncio.sleep(HEARTBEAT_SECONDS)


async def _beat(db_mgr: Any, org_id: str, user_id: str) -> None:
    key, now = (id(db_mgr), org_id, user_id), time.monotonic()
    if now - _beats.get(key, float("-inf")) < _SHARED_BEAT_SECONDS:
        return
    if len(_beats) >= _MAX_BEATS:
        _beats.clear()
    _beats[key] = now
    statement = insert(OpenPageModel).values(
        org_id=org_id, user_id=user_id, seen_at=int(time.time())
    )
    statement = statement.on_conflict_do_update(
        index_elements=["org_id", "user_id"],
        set_={"seen_at": func.greatest(OpenPageModel.seen_at, statement.excluded.seen_at)},
    )
    try:
        async with db_mgr.session(tenant_org_id=org_id) as session:
            await session.execute(statement)
    except BaseException:
        _beats.pop(key, None)
        raise


async def forget_closed_pages(admin_manager: Any) -> None:
    """Drop who has not been here for a day."""
    async with admin_manager.session() as session:
        await session.execute(
            delete(OpenPageModel).where(
                OpenPageModel.seen_at < int(time.time()) - _FORGET_AFTER_SECONDS
            )
        )
