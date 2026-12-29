"""Migration 103 on data made before it, run by a schema owner that sees no row under forced
RLS unless it says so: same-named skills are renamed, never deleted, and a skill the
synchronisation had switched off is still switched back on, and what a passing failure left
behind is read again."""

from __future__ import annotations

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from tests.integration.test_ordinary_schema_owner import (
    ADMIN_URL,
    Database,
    MakeDatabase,
    make_database,
)

__all__ = ["make_database"]
pytestmark = pytest.mark.skipif(not ADMIN_URL, reason="ADMIN_DATABASE_URL not configured")


async def _seed(db: Database) -> None:
    await db.seed("organizations", id="o1", name="O", slug="o", settings={})
    for skill_id, name, saved in (
        ("skill-older", "deploy", 1),
        ("skill-newer", "deploy", 2),
        ("skill-followed", "review", 1),
        ("skill-byhand", "review", 2),
    ):
        await db.seed(
            "custom_skills", id=skill_id, org_id="o1", scope="org", name=name, body="b",
            updated_at=saved,
        )  # fmt: skip
    await db.seed(
        "external_sources", id="src1", org_id="o1", scope="org", name="S", repository="a/b",
        ref="main", auth="app", status="ok", catalogue={"commit": "c1", "entries": []},
    )  # fmt: skip
    await db.seed(
        "external_source_links", id="lnk1", org_id="o1", source_id="src1", kind="skill",
        object_id="skill-followed", path="p", status="missing", files=[], commit="c1",
        digest="d", problem="Not carried: run.sh: refused (403)",
    )  # fmt: skip


@pytest.mark.asyncio
async def test_an_ordinary_owner_renames_duplicates_and_keeps_every_skill(
    make_database: MakeDatabase,
) -> None:
    db = await make_database(True)
    await db.alembic("upgrade", "098_mission_run_queue")
    await _seed(db)
    await db.alembic("upgrade", "head")

    async with db.admin.session() as session:
        names = dict((await session.execute(text("SELECT id, name FROM custom_skills"))).all())
        switched = await session.scalar(
            text("SELECT deactivated_by_sync FROM external_source_links")
        )
        forced = await session.scalar(
            text(
                "SELECT count(*) FROM pg_class WHERE relforcerowsecurity AND relname IN "
                "('custom_skills', 'external_source_links', 'custom_skill_versions', "
                "'external_sources')"
            )
        )
        again = (
            await session.execute(
                text(
                    "SELECT s.catalogue ->> 'commit', l.commit, l.digest "
                    "FROM external_sources s, external_source_links l"
                )
            )
        ).one()
    assert tuple(again) == ("", "", ""), "both are read again at the next synchronisation"
    assert names == {
        "skill-newer": "deploy",
        "skill-older": "deploy-skill-older",
        "skill-followed": "review",
        "skill-byhand": "review-skill-byhand",
    }
    assert switched is True and forced == 4
    with pytest.raises(IntegrityError):
        await db.seed(
            "custom_skills", id="skill-again", org_id="o1", scope="org", name="deploy", body=""
        )
    await db.alembic("downgrade", "098_mission_run_queue")
    await db.alembic("upgrade", "head")
