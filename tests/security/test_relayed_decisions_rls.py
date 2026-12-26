"""A decision on its way between replicas is its organization's own, under forced RLS."""

from __future__ import annotations

import time

from api.db.models import RelayedDecisionModel
from api.db.session import DatabaseSessionManager
from api.services.audit import RetentionSweeper
from api.services.relayed_decisions import ABANDONED_AFTER_SECONDS, RelayedDecisions

from tests.support.rls import (
    TEST_DATABASE_URL,
    assert_cannot_write_into,
    assert_isolated,
    needs_postgres,
    new_id,
    two_orgs,
)


@needs_postgres
async def test_a_relayed_decision_is_isolated_and_can_be_taken_only_once() -> None:
    db = DatabaseSessionManager(TEST_DATABASE_URL)
    try:
        org_a, org_b = await two_orgs(db)
        relayed = RelayedDecisions(db)
        relay_id = await relayed.put(org_a, {"custom_text": "the answer"})
        taken: list[str] = []

        await assert_isolated(db, RelayedDecisionModel, org_a, org_b)
        assert not await relayed.take(org_b, relay_id, lambda body: taken.append("b"))
        assert not await relayed.withdraw(org_b, relay_id)
        foreign = RelayedDecisionModel(
            id=new_id("relay")[:32], org_id=org_a, body={}, created_at=int(time.time())
        )
        await assert_cannot_write_into(db, org_b, foreign)
        assert await relayed.take(org_a, relay_id, lambda body: taken.append(body["custom_text"]))
        assert not await relayed.withdraw(org_a, relay_id), "what was taken is not given back"
        assert taken == ["the answer"]
    finally:
        await db.close()


@needs_postgres
async def test_a_decision_its_sender_left_behind_is_swept_away() -> None:
    db = DatabaseSessionManager(TEST_DATABASE_URL)
    try:
        org, _ = await two_orgs(db)
        relayed = RelayedDecisions(db)
        relay_id = await relayed.put(org, {"custom_text": "the answer"})
        sweeper = RetentionSweeper(db)

        await sweeper.sweep()
        assert await _held(db, org, relay_id), "one still on its way is kept"
        await sweeper.sweep(now=int(time.time()) + ABANDONED_AFTER_SECONDS + 1)
        assert not await _held(db, org, relay_id)
    finally:
        await db.close()


async def _held(db: DatabaseSessionManager, org_id: str, relay_id: str) -> bool:
    async with db.session(tenant_org_id=org_id) as session:
        return await session.get(RelayedDecisionModel, relay_id) is not None
