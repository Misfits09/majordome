"""What a mission's owner may still do with it.

A personal mission runs as its owner, with their keys and permissions, long after they saved it:
their role is read when each run starts, not only then. One whose role no longer lets them change
anything has the mission switched off, as an agent they lost does (``agent_access``).
"""

from __future__ import annotations

import logging
from typing import Any

from api.auth.roles import can_write
from api.db.models import UserModel
from api.db.store import auto_provision_tenants_enabled
from api.services.guest_ids import guest_platform
from api.services.memberships import role_in
from specifications.interfaces.automation import Mission

logger = logging.getLogger(__name__)

OWNER_BLOCKED_STATUS = "blocked: owner is read-only"
OWNER_BLOCKED = "Its owner's role no longer lets them run it."


async def member_may_write(db_mgr: Any, org_id: str, user_id: str) -> bool:
    """Whether the person holds, now, a role in the organization that may change things. Without
    a database there are no roles to read. A chat guest has no role to lose: its row says
    ``viewer`` to keep it out of the cockpit, while its threads are worked in like any other."""
    if (
        db_mgr is None
        or getattr(db_mgr, "session_factory", None) is None
        or guest_platform(user_id)
    ):
        return True
    async with db_mgr.session(tenant_org_id=org_id) as session:
        if await session.get(UserModel, user_id) is None:
            # Development and tests make people as they are first seen.
            return auto_provision_tenants_enabled()
        role = await role_in(session, user_id, org_id)
    return role is not None and can_write([role])


async def owner_may_run(db_mgr: Any, mission: Mission) -> bool:
    """A team's or the organization's mission runs as itself; a personal one as its owner."""
    if mission.scope != "user" or not mission.user_id:
        return True
    return await member_may_write(db_mgr, mission.org_id, mission.user_id)
