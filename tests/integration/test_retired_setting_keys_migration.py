"""Migration 113 on a database in use, run by a schema owner that is no superuser."""

from __future__ import annotations

import pytest
from sqlalchemy import text

from tests.integration.test_ordinary_schema_owner import (
    ADMIN_URL,
    MakeDatabase,
    make_database,
)

__all__ = ["make_database"]
pytestmark = pytest.mark.skipif(not ADMIN_URL, reason="ADMIN_DATABASE_URL not configured")

BEFORE = "112_retention"
RETIRED = {
    ("routing", "mode"),
    ("routing", "fast_model"),
    ("routing", "economy_model"),
    ("governance", "provider_allowlist"),
    ("governance", "zero_retention"),
    ("governance", "region"),
    ("budgets", "byok_policy"),
    ("github", "pr_creation_policy"),
    ("github", "commit_signing_mode"),
}


async def test_no_stored_row_uses_a_retired_key_afterwards(make_database: MakeDatabase) -> None:
    db = await make_database(True)
    await db.alembic("upgrade", BEFORE)
    await db.seed("organizations", id="o1", name="O", slug="o", settings={})

    async def stored(row_id: str, domain: str, config: dict[str, object], *locked: str) -> None:
        await db.seed("org_settings", id=row_id, org_id="o1", domain=domain, config=config,
                      locked_keys=list(locked), created_at=1, updated_at=1)  # fmt: skip

    await stored("r1", "governance", {"zero_retention": True, "region": "eu"}, "zero_retention")
    await stored("r2", "budgets", {"byok_policy": "user_keys"})
    await stored(
        "r3",
        "github",
        {"pr_creation_policy": "as_bot", "commit_signing_mode": "gpg_key", "signing": "none"},
        "pr_creation_policy",
    )

    await db.alembic("upgrade", "head")

    async with db.admin.session() as session:
        rows = await session.execute(
            text("SELECT domain, config, locked_keys FROM org_settings WHERE org_id = 'o1'")
        )
        after = {domain: (config, sorted(locked)) for domain, config, locked in rows}
    left = {(d, k) for d, (config, locked) in after.items() for k in [*config, *locked]}
    assert not left & RETIRED
    assert after["models"] == (
        {"zero_retention": True, "region": "eu", "member_keys": "preferred"},
        ["zero_retention"],
    )
    # The value the new key already held stays.
    assert after["github"] == ({"publish_as": "bot", "signing": "none"}, ["publish_as"])
    forced = "SELECT relforcerowsecurity FROM pg_class WHERE relname = 'org_settings'"
    async with db.admin.session() as session:
        assert (await session.execute(text(forced))).scalar_one() is True


async def test_long_tasks_left_active_by_an_earlier_release_are_closed(
    make_database: MakeDatabase,
) -> None:
    db = await make_database(True)
    await db.alembic("upgrade", BEFORE)
    await db.seed("organizations", id="o1", name="O", slug="o", settings={})
    await db.seed("users", id="u1", org_id="o1", email="u1@example.test")
    for session_id, status in (("s1", "active"), ("s2", "cancelled")):
        await db.seed("sessions", id=session_id, org_id="o1", user_id="u1", title="T")
        await db.seed("session_goals", id=f"g-{session_id}", org_id="o1", session_id=session_id,
                      description="Long", status=status, created_at=1, updated_at=1)  # fmt: skip

    await db.alembic("upgrade", "head")

    async with db.admin.session() as session:
        rows = await session.execute(text("SELECT session_id, status FROM session_goals"))
        assert {row[0]: row[1] for row in rows} == {"s1": "completed", "s2": "cancelled"}
        forced = "SELECT relforcerowsecurity FROM pg_class WHERE relname = 'session_goals'"
        assert (await session.execute(text(forced))).scalar_one() is True
