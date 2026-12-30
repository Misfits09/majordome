"""Ids of ``users`` rows, which never say by themselves who a person is.

The id written from an address is kept because accounts have one, but it is not unique to the
address: ``x.y@corp.test`` and ``x_y@corp.test`` give the same.
"""

from __future__ import annotations

import uuid
from typing import Any

from api.db.models import UserModel

ID_PREFIX = "usr_"
# The member a team's or the organization's mission works as.
SERVICE_MEMBER_PREFIX = "mission_"
MAX_ID_LENGTH = 64


def id_from_address(email: str) -> str:
    return f"{ID_PREFIX}{email.replace('@', '_').replace('.', '_')}"


def random_user_id() -> str:
    return f"{ID_PREFIX}{uuid.uuid4().hex[:12]}"


async def free_user_id(session: Any, wanted: str) -> str:
    """``wanted`` for a new account, or a random id when it is somebody else's or too long."""
    if len(wanted) > MAX_ID_LENGTH or await session.get(UserModel, wanted) is not None:
        return random_user_id()
    return wanted
