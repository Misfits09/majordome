"""The usage ledger on a month and on years of calls, on PostgreSQL under row-level security."""

from __future__ import annotations

import asyncio
import os
import random
import uuid
from collections.abc import AsyncIterator
from dataclasses import asdict
from datetime import UTC, datetime
from typing import Any

import pytest
from api.bootstrap.background import retention_policy_for
from api.db.models import OrganizationModel, UsageEventModel
from api.db.session import DatabaseSessionManager
from api.services.audit import RetentionSweeper
from api.services.session_usage import TurnWindow, summarize_session_usage
from api.services.settings import save_org_config
from api.services.usage import GROUPINGS, UsageLedger
from sqlalchemy import event, insert, text

from specifications.interfaces.llm import UsageEvent

pytestmark = pytest.mark.skipif(not os.getenv("TEST_DATABASE_URL"), reason="needs PostgreSQL")

DAY = 86_400


@pytest.fixture
async def managers(
    tenant_rows: None,
) -> AsyncIterator[tuple[DatabaseSessionManager, DatabaseSessionManager]]:
    app = DatabaseSessionManager(os.environ["TEST_DATABASE_URL"])
    admin = DatabaseSessionManager(os.environ["ADMIN_DATABASE_URL"])
    yield app, admin
    await app.close()
    await admin.close()


@pytest.fixture
async def org(
    managers: tuple[DatabaseSessionManager, DatabaseSessionManager],
) -> AsyncIterator[str]:
    _, admin = managers
    name = f"usage_{uuid.uuid4().hex[:8]}"
    async with admin.session() as session:
        session.add(OrganizationModel(id=name, name=name, slug=name))
    yield name
    async with admin.session() as session:
        await session.execute(text("DELETE FROM organizations WHERE id = :o"), {"o": name})


def _calls(org: str, count: int, *, start: int, seconds: int) -> list[UsageEvent]:
    """Calls of a few people, agents and models over ``seconds``, some from before attribution."""
    pick = random.Random(7)
    return [
        UsageEvent(
            org_id=org,
            user_id=pick.choice(["ann", "bob", "cy"]),
            model=pick.choice(["m/large", "m/small"]),
            prompt_tokens=pick.randrange(200_000),
            completion_tokens=pick.randrange(4_000),
            cost_usd=pick.randrange(1, 4000) / 1000,
            session_id=pick.choice(["s1", "s2", "s3", None]),
            cache_read_tokens=pick.randrange(90_000),
            cache_creation_tokens=pick.randrange(9_000),
            key_source=pick.choice(["platform", "org", "user"]),
            created_at=start + pick.randrange(seconds),
            agent_id=pick.choice(["coder", "", None]),
            credential_id=pick.choice(["key-1", None]),
            requester_user_id=pick.choice(["ann", "dan", "", None]),
        )
        for _ in range(count)
    ]


async def _store(admin: DatabaseSessionManager, calls: list[UsageEvent]) -> None:
    columns = set(UsageEventModel.__table__.columns.keys())
    rows = [
        {"id": f"use_{uuid.uuid4().hex[:20]}"}
        | {name: value for name, value in asdict(call).items() if name in columns}
        for call in calls
    ]
    async with admin.session(tenant_org_id=calls[0].org_id) as session:
        for start in range(0, len(rows), 1000):
            await session.execute(insert(UsageEventModel), rows[start : start + 1000])


def _in_memory(calls: list[UsageEvent]) -> UsageLedger:
    ledger = UsageLedger(None)
    ledger._memory.extend(calls)
    return ledger


async def test_the_usage_page_adds_up_a_busy_month_in_the_database(
    managers: tuple[DatabaseSessionManager, DatabaseSessionManager], org: str
) -> None:
    app, admin = managers
    calls = _calls(org, 20_000, start=1_000_000, seconds=30 * 86400)
    await _store(admin, calls)
    answers: list[tuple[str, int]] = []

    def note(_c: Any, cursor: Any, statement: str, *_: Any) -> None:
        if "usage_events" in statement:
            answers.append((statement, cursor.rowcount))

    ledger, expected = UsageLedger(app), _in_memory(calls)
    event.listen(app.engine.sync_engine, "after_cursor_execute", note)
    everyone = await ledger.report(org, since=1_500_000, by=GROUPINGS)
    one = await ledger.report(org, since=0, user_id="ann", by=("agent",))
    nothing = await ledger.report(org, since=10**10, by=GROUPINGS)

    assert everyone == await expected.report(org, since=1_500_000, by=GROUPINGS)
    assert one == await expected.report(org, since=0, user_id="ann", by=("agent",))
    assert nothing == await expected.report(org, since=10**10, by=GROUPINGS)
    recent = [call for call in calls if call.created_at >= 1_500_000]
    assert everyone.summary["calls"] == len(recent) > 10_000
    assert everyone.summary["prompt_tokens"] == sum(call.prompt_tokens for call in recent)
    groups = 1 + len(everyone.summary["models"]) + sum(map(len, everyone.groups.values()))
    assert answers[0][1] == groups, "the calls themselves are not read"
    assert len(answers) == 3, "one pass over the calls for each page"


@pytest.mark.setting("governance.usage_detail_months")
async def test_old_calls_become_daily_sums_and_every_total_stays(
    managers: tuple[DatabaseSessionManager, DatabaseSessionManager], org: str
) -> None:
    app, admin = managers
    now = int(datetime(2026, 12, 30, 15, tzinfo=UTC).timestamp())
    kept_from = int(datetime(2026, 1, 30, tzinfo=UTC).timestamp())
    calls = _calls(org, 12_000, start=kept_from - 10 * DAY, seconds=20 * DAY)
    turn: dict[str, UsageEvent] = {}
    for call in calls:
        call.turn_id = f"{call.session_id}-{call.created_at // 3600}"
        first = turn.setdefault(call.turn_id, call)
        for who in ("user_id", "requester_user_id", "agent_id", "credential_id", "key_source"):
            setattr(call, who, getattr(first, who))
    turns = [TurnWindow(n, kept_from + n * 3600, None, "completed") for n in range(-240, 240)]
    # The sums of one day that no integer column would hold.
    calls += [
        UsageEvent(
            org_id=org, user_id="ann", model="m/large", prompt_tokens=2_000_000_000,
            completion_tokens=1, cost_usd=1.0, created_at=kept_from - 5 * DAY + n,
        )
        for n in range(3)
    ]  # fmt: skip
    await _store(admin, calls)

    async def answers() -> list[Any]:
        ledger = UsageLedger(app)
        windows = [0, kept_from - 3 * DAY, kept_from, kept_from + 2 * DAY]
        pages = [await ledger.report(org, since=since, by=GROUPINGS) for since in windows]
        return pages + [
            summarize_session_usage(s, await ledger.session_events(org, s), turns)
            for s in ("s1", "s2")
        ]

    before = await answers()
    await save_org_config(app, org, "governance", {"usage_detail_months": 0}, [])
    replicas = [
        RetentionSweeper(admin, policy_provider=lambda o: retention_policy_for(admin, o))
        for _ in range(2)
    ]
    assert "usage_events" not in await replicas[0].sweep(now), "0 keeps every call"
    await save_org_config(app, org, "governance", {"usage_detail_months": 11}, [])
    swept = await asyncio.gather(*(replica.sweep(now) for replica in replicas))

    old = [call for call in calls if call.created_at < kept_from]
    assert sum(counts.get("usage_events", 0) for counts in swept) == len(old) > 5_000
    assert await answers() == before
    async with admin.session(tenant_org_id=org) as session:
        rows, stood_for = (
            await session.execute(
                text(
                    "SELECT count(*), sum(daily_calls) FROM usage_events "
                    "WHERE org_id = :o AND created_at < :t"
                ),
                {"o": org, "t": kept_from},
            )
        ).one()
        untouched = await session.scalar(
            text("SELECT count(*) FROM usage_events WHERE org_id = :o AND daily_calls IS NULL"),
            {"o": org},
        )
    assert stood_for == len(old) > 3 * rows
    assert untouched == len(calls) - len(old)
