"""Rows computed from others go once nothing reads them, and never one that is in use."""

from __future__ import annotations

import os
import time
from collections.abc import AsyncIterator
from typing import Any

import pytest
from api.bootstrap.background import retention_policy_for
from api.db.session import DatabaseSessionManager
from api.services import derived_retention
from api.services.audit import RetentionSweeper
from api.services.code_index import CodeEmbeddings
from api.services.settings import save_org_config
from sqlalchemy import text

from tests.integration.test_ordinary_schema_owner import Database

pytestmark = pytest.mark.skipif(not os.getenv("TEST_DATABASE_URL"), reason="needs PostgreSQL")

DAY = 86_400
ORG = "test_org"
VECTOR = [1.0] + [0.0] * 1535


@pytest.fixture
async def db(tenant_rows: None) -> AsyncIterator[Database]:
    admin = DatabaseSessionManager.for_maintenance(os.environ["ADMIN_DATABASE_URL"])
    yield Database("", os.environ["TEST_DATABASE_URL"], admin)
    async with admin.session() as session:
        await session.execute(text("DELETE FROM session_event_counters WHERE session_id ~ '^dr_'"))
    await admin.close()


def _sweeper(db: Database) -> RetentionSweeper:
    return RetentionSweeper(
        db.admin, policy_provider=lambda org_id: retention_policy_for(db.admin, org_id)
    )


async def _column(db: Database, statement: str) -> list[Any]:
    async with db.admin.session(tenant_org_id=ORG) as session:
        return sorted((await session.execute(text(statement))).scalars())


@pytest.mark.setting("governance.code_embedding_retention_days")
async def test_the_embeddings_of_code_nobody_searches_go(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(derived_retention, "BATCH", 2)  # Several rounds.
    long_ago = int(time.time()) - 90 * DAY
    app = DatabaseSessionManager(db.app_url)
    for name in ("used", "old1", "old2", "old3", "old4", "old5"):
        await db.seed(
            "code_embeddings", id=f"ce_{name}", org_id=ORG, model="m", content_hash=name,
            embedding=VECTOR, created_at=long_ago, last_used_at=long_ago,
        )  # fmt: skip
    hashes = "SELECT content_hash FROM code_embeddings"

    await save_org_config(app, ORG, "governance", {"code_embedding_retention_days": 0}, [])
    await _sweeper(db).sweep()
    assert len(await _column(db, hashes)) == 6, "0 keeps them"

    # A search reads one of them; the next sweep sees that.
    assert await CodeEmbeddings(app)._load(ORG, "m", ["used", "new"]) == {"used": VECTOR}
    await save_org_config(app, ORG, "governance", {"code_embedding_retention_days": 60}, [])
    counts = await _sweeper(db).sweep()

    assert counts["code_embeddings"] == 5
    assert await _column(db, hashes) == ["used"]
    await app.close()


async def test_counters_go_with_their_window_and_their_session(db: Database) -> None:
    now = int(time.time())
    old = now - 70 * DAY
    await db.seed("sessions", id="dr_s", org_id=ORG, user_id="user_1", source="web_ui")
    await db.seed(
        "spend_limits", id="dr_l", org_id=ORG, subject_kind="org", period="month", amount_usd=1
    )
    for key, window, updated in (
        ("org closed", old - 30 * DAY, old),
        ("org this month", now - DAY, now),
        ("org forever", 0, old),
        ("org|turn:over", 0, old),
        ("org|turn:running", 0, now),
        ("org|session:dr_s", 0, old),
        ("org|session:gone", 0, old),
    ):
        await db.seed(
            "spend_counters", limit_id="dr_l", org_id=ORG, subject_key=key, window_start=window,
            spent_usd=1, reserved_usd=0, updated_at=updated,
        )  # fmt: skip
    for session_id, updated in (("dr_s", old), ("dr_gone", old), ("dr_new", now)):
        await db.seed("session_event_counters", session_id=session_id, updated_at=updated)

    await _sweeper(db).sweep()

    assert await _column(db, "SELECT subject_key FROM spend_counters") == [
        "org forever", "org this month", "org|session:dr_s", "org|turn:running",
    ]  # fmt: skip
    event_counters = "SELECT session_id FROM session_event_counters WHERE session_id ~ '^dr_'"
    assert await _column(db, event_counters) == ["dr_new", "dr_s"]
