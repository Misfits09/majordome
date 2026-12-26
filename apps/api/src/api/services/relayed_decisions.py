"""A decision on its way to the replica running a turn, kept in ``relayed_decisions``.

Deleting the row is how a replica has the last word on it: the one holding the turn's gate
deletes it as it acts, the one that sent it deletes it to give up. Exactly one of them can, so a
decision reported as not taken is never acted on later.
"""

from __future__ import annotations

import json
import time
import uuid
from collections.abc import Callable
from typing import Any

from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncSession

from api.db.models import RelayedDecisionModel
from api.db.session import DatabaseSessionManager
from specifications.interfaces.agent import AnswerNotTakenError

MAX_RELAYED_CHARS = 1_000_000
# A row this old belongs to a sender that stopped before it withdrew it.
ABANDONED_AFTER_SECONDS = 60


class RelayedDecisions:
    def __init__(self, db_mgr: DatabaseSessionManager) -> None:
        self._db = db_mgr

    async def put(self, org_id: str, body: dict[str, Any]) -> str:
        if len(json.dumps(body)) > MAX_RELAYED_CHARS:
            raise AnswerNotTakenError(
                "That answer is too long to pass on to the server running the turn. Shorten it, "
                "or attach the text as a file."
            )
        relay_id = uuid.uuid4().hex
        now = int(time.time())
        async with self._db.session(tenant_org_id=org_id) as session:
            await delete_abandoned(session, org_id, now)
            session.add(RelayedDecisionModel(id=relay_id, org_id=org_id, body=body, created_at=now))
        return relay_id

    async def take(
        self, org_id: str, relay_id: str, apply: Callable[[dict[str, Any]], None]
    ) -> bool:
        """Delete the decision and ``apply`` it in one step; False when it was withdrawn.

        An ``apply`` that raises leaves the row as it was.
        """
        async with self._db.session(tenant_org_id=org_id) as session:
            body = await session.scalar(_deleting(org_id, relay_id))
            if body is None:
                return False
            apply(dict(body))
        return True

    async def withdraw(self, org_id: str, relay_id: str) -> bool:
        """Give up on the decision; False when a replica has already taken it."""
        async with self._db.session(tenant_org_id=org_id) as session:
            return await session.scalar(_deleting(org_id, relay_id)) is not None


async def delete_abandoned(session: AsyncSession, org_id: str, now: int) -> None:
    """Drop the decisions whose sender stopped before it could withdraw them."""
    await session.execute(
        delete(RelayedDecisionModel).where(
            RelayedDecisionModel.org_id == org_id,
            RelayedDecisionModel.created_at < now - ABANDONED_AFTER_SECONDS,
        )
    )


def _deleting(org_id: str, relay_id: str) -> Any:
    return (
        delete(RelayedDecisionModel)
        .where(RelayedDecisionModel.org_id == org_id, RelayedDecisionModel.id == relay_id)
        .returning(RelayedDecisionModel.body)
    )
