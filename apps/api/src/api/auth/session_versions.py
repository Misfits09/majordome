"""Ending the sign-ins a person has made.

A session token is signed and kept by the browser; nothing on the server lists them. Each carries
the version of its person's sign-ins at the time, so raising the stored one ends them all, on every
replica, within ``ROLE_CACHE_TTL_SECONDS`` (``roles.with_live_roles`` compares them).
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import select, update

from api.auth.roles import invalidate_role
from api.db.models import UserModel


async def session_version_of(db_mgr: Any, user_id: str) -> int:
    """The version a new sign-in of this person is made under."""
    if db_mgr is None or getattr(db_mgr, "session_factory", None) is None:
        return 0
    async with db_mgr.session() as session:
        stored = await session.scalar(
            select(UserModel.session_version).where(UserModel.id == user_id)
        )
    return int(stored or 0)


async def end_sign_ins(db_mgr: Any, user_id: str) -> int:
    """End every sign-in the person has; the version for the one that may go on."""
    if db_mgr is None or getattr(db_mgr, "session_factory", None) is None:
        return 0
    async with db_mgr.session() as session:
        raised = await session.scalar(
            update(UserModel)
            .where(UserModel.id == user_id)
            .values(session_version=UserModel.session_version + 1)
            .returning(UserModel.session_version)
        )
    invalidate_role(user_id)
    return int(raised or 0)
