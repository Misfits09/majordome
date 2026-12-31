"""What waits for a person, who has the cockpit open and what the agent's pull requests became are
their organization's own, under forced RLS."""

from __future__ import annotations

import time

from api.db.models import InputRequestModel, OpenedPullRequestModel, OpenPageModel
from api.db.session import DatabaseSessionManager

from tests.support.rls import (
    TEST_DATABASE_URL,
    assert_cannot_write_into,
    assert_isolated,
    needs_postgres,
    new_id,
    two_orgs,
)


@needs_postgres
async def test_requests_presence_and_results_stay_in_their_organization() -> None:
    db = DatabaseSessionManager(TEST_DATABASE_URL)
    try:
        org_a, org_b = await two_orgs(db)
        now = int(time.time())

        def rows() -> list[InputRequestModel | OpenPageModel | OpenedPullRequestModel]:
            name = new_id("r")
            return [
                OpenPageModel(org_id=org_a, user_id=name, seen_at=now),
                InputRequestModel(
                    org_id=org_a, session_id=name, gate_id="g", user_id="u", opened_at=now
                ),
                OpenedPullRequestModel(
                    id=name, org_id=org_a, forge="github", repository=f"acme/{name}", number=1,
                    url="https://github.com/acme/x/pull/1", session_id=name, opened_at=now,
                ),
            ]  # fmt: skip

        for row, foreign in zip(rows(), rows(), strict=True):
            async with db.session(tenant_org_id=org_a) as session:
                session.add(row)
            await assert_isolated(db, type(row), org_a, org_b)
            await assert_cannot_write_into(db, org_b, foreign)
    finally:
        await db.close()
