"""Migration 110 on settings saved before it, run by a schema owner that sees no row under
forced RLS unless it says so: copies of the defaults go, choices and locks stay."""

from __future__ import annotations

import pytest
from config_engine.registry import system_defaults
from sqlalchemy import text

from tests.integration.test_ordinary_schema_owner import (
    ADMIN_URL,
    MakeDatabase,
    make_database,
)

__all__ = ["make_database"]
pytestmark = pytest.mark.skipif(not ADMIN_URL, reason="ADMIN_DATABASE_URL not configured")


@pytest.mark.asyncio
async def test_an_ordinary_owner_drops_only_the_copies_of_the_defaults(
    make_database: MakeDatabase,
) -> None:
    db = await make_database(True)
    await db.alembic("upgrade", "107_login_failures")
    defaults = system_defaults("governance")
    for org in ("o1", "o2"):
        await db.seed("organizations", id=org, name=org, slug=org, settings={})
        await db.seed(
            "org_settings", id=f"cfg-{org}", org_id=org, domain="governance",
            config={
                "audit_retention_days": defaults["audit_retention_days"],
                "block_internal_subnets": defaults["block_internal_subnets"],
                "session_retention_days": 30,
                "pii_redaction_enabled": defaults["pii_redaction_enabled"],
            },
            locked_keys=["pii_redaction_enabled"],
        )  # fmt: skip

    await db.alembic("upgrade", "head")

    async with db.admin.session() as session:
        rows = (await session.execute(text("SELECT config, locked_keys FROM org_settings"))).all()
        forced = await session.scalar(
            text("SELECT relforcerowsecurity FROM pg_class WHERE relname = 'org_settings'")
        )
    assert [tuple(row) for row in rows] == [
        (
            {
                "session_retention_days": 30,
                "pii_redaction_enabled": defaults["pii_redaction_enabled"],
            },
            ["pii_redaction_enabled"],
        )
    ] * 2
    assert forced is True
    await db.alembic("downgrade", "107_login_failures")
    await db.alembic("upgrade", "head")
