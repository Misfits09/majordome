"""external_sources, external_source_links, custom_skill_files and custom_skill_versions under
PostgreSQL row-level security: another organization sees, changes and deletes nothing, and a periodic claim takes each
source once."""

from __future__ import annotations

import os
import time
import uuid

import pytest
from api.db.models import (
    CustomSkillFileModel,
    CustomSkillModel,
    CustomSkillVersionModel,
    ExternalSourceLinkModel,
    ExternalSourceModel,
    OrganizationModel,
)
from api.db.session import DatabaseSessionManager
from api.services.external_sources import PostgresExternalSourceStore
from api.services.skill_files import (
    delete_files_of,
    files_of_skill,
    save_files,
    validate_files,
)
from api.services.skill_versions import keep, snapshot, versions_of
from sqlalchemy import delete, select

from specifications.interfaces.external_sources import (
    Catalogue,
    CatalogueEntry,
    ExternalSource,
    LinkedFile,
    SourceLink,
)

TEST_DATABASE_URL = os.getenv("TEST_DATABASE_URL")
# Unique per run: the database may be shared with an earlier one.
SKILL_A, SKILL_B = f"skill-a-{uuid.uuid4().hex[:8]}", f"skill-b-{uuid.uuid4().hex[:8]}"
ADMIN_DATABASE_URL = os.getenv("ADMIN_DATABASE_URL")

pytestmark = pytest.mark.skipif(
    not TEST_DATABASE_URL, reason="Requires disposable test PostgreSQL with RLS"
)


async def _org(db: DatabaseSessionManager) -> str:
    org = f"org_{uuid.uuid4().hex[:12]}"
    async with db.session(tenant_org_id=org) as s:
        s.add(OrganizationModel(id=org, name=org, slug=org, created_at=int(time.time())))
    return org


def _source(org: str) -> ExternalSource:
    return ExternalSource(
        id=f"src_{uuid.uuid4().hex[:12]}",
        org_id=org,
        name="Agent skills",
        repository="acme/agent-skills",
        ref="main",
        catalogue=Catalogue(
            commit="c1", entries=(CatalogueEntry(kind="skill", path="a", name="a"),)
        ),
        next_sync_at=0,
    )


@pytest.mark.asyncio
async def test_sources_and_links_are_isolated() -> None:
    assert TEST_DATABASE_URL is not None
    db = DatabaseSessionManager(TEST_DATABASE_URL)
    org_a, org_b = await _org(db), await _org(db)
    store = PostgresExternalSourceStore(db)
    source = await store.save_source(_source(org_a))
    await store.save_link(
        SourceLink(
            id=f"lnk_{uuid.uuid4().hex[:12]}",
            org_id=org_a,
            source_id=source.id,
            kind="skill",
            object_id="skill-1",
            path="a",
            files=[LinkedFile("scripts/run.sh", "echo hi", executable=True)],
        )
    )

    assert await store.get_source(org_b, source.id) is None
    assert await store.list_sources(org_b) == []
    assert await store.links_of_source(org_b, source.id) == []
    assert await store.links_of_objects(org_b, "skill", ["skill-1"]) == {}
    assert await store.delete_source(org_b, source.id) is False
    async with db.session(tenant_org_id=org_b) as s:
        # RLS, not a WHERE clause: an unfiltered read as B still sees none of A's rows.
        assert (await s.execute(select(ExternalSourceModel))).scalars().all() == []
        assert (await s.execute(select(ExternalSourceLinkModel))).scalars().all() == []

    stored = await store.get_source(org_a, source.id)
    assert stored is not None and stored.catalogue is not None
    assert stored.catalogue.entry("a") is not None
    links = await store.links_of_objects(org_a, "skill", ["skill-1"])
    assert links["skill-1"].files == [LinkedFile("scripts/run.sh", "echo hi", executable=True)]
    assert await store.delete_source(org_a, source.id) is True
    assert await store.links_of_objects(org_a, "skill", ["skill-1"]) == {}


@pytest.mark.asyncio
@pytest.mark.skipif(not ADMIN_DATABASE_URL, reason="Claims run on the schema-owner connection")
async def test_a_due_source_is_claimed_once() -> None:
    assert TEST_DATABASE_URL is not None and ADMIN_DATABASE_URL is not None
    db = DatabaseSessionManager(TEST_DATABASE_URL)
    admin = DatabaseSessionManager(ADMIN_DATABASE_URL)
    org = await _org(db)
    store = PostgresExternalSourceStore(db, admin)
    source = await store.save_source(_source(org))
    now = int(time.time())

    first = await store.claim_due(now, 900)
    second = await store.claim_due(now, 900)

    assert source.id in {s.id for s in first}
    assert source.id not in {s.id for s in second}
    await admin.close()


async def _skill(db: DatabaseSessionManager, org: str, skill_id: str) -> None:
    now = int(time.time())
    async with db.session(tenant_org_id=org) as s:
        s.add(
            CustomSkillModel(
                id=skill_id,
                org_id=org,
                name=skill_id,
                description="",
                body="# Steps",
                runtime="text",
                is_active=True,
                created_at=now,
                updated_at=now,
            )
        )


@pytest.mark.asyncio
async def test_the_files_of_a_skill_are_isolated() -> None:
    assert TEST_DATABASE_URL is not None
    db = DatabaseSessionManager(TEST_DATABASE_URL)
    org_a, org_b = await _org(db), await _org(db)
    await _skill(db, org_a, SKILL_A)
    await _skill(db, org_b, SKILL_B)
    await save_files(db, org_a, SKILL_A, validate_files([LinkedFile("references/a.md", "mine")]))

    assert await files_of_skill(db, org_b, SKILL_A) == []
    async with db.session(tenant_org_id=org_b) as s:
        # RLS, not a WHERE clause: an unfiltered read as B still sees none of A's rows.
        assert (await s.execute(select(CustomSkillFileModel))).scalars().all() == []

    await save_files(db, org_b, SKILL_B, validate_files([LinkedFile("references/a.md", "theirs")]))
    await delete_files_of(db, org_a, SKILL_B)
    assert await files_of_skill(db, org_a, SKILL_A) == [LinkedFile("references/a.md", "mine")]
    assert await files_of_skill(db, org_b, SKILL_B) == [LinkedFile("references/a.md", "theirs")]


@pytest.mark.asyncio
async def test_the_versions_of_a_skill_are_isolated_and_go_with_it() -> None:
    assert TEST_DATABASE_URL is not None
    db = DatabaseSessionManager(TEST_DATABASE_URL)
    org_a, org_b = await _org(db), await _org(db)
    skill_id = f"skill-{uuid.uuid4().hex[:8]}"
    await _skill(db, org_a, skill_id)
    before = await snapshot(db, org_a, skill_id)
    async with db.session(tenant_org_id=org_a) as s:
        row = await s.get(CustomSkillModel, skill_id)
        assert row is not None
        row.body = "# Changed"
    await keep(db, org_a, before, "edit")

    assert await versions_of(db, org_b, skill_id) == []
    async with db.session(tenant_org_id=org_b) as s:
        assert (await s.execute(select(CustomSkillVersionModel))).scalars().all() == []
    assert [v.body for v in await versions_of(db, org_a, skill_id)] == ["# Steps"]

    async with db.session(tenant_org_id=org_a) as s:
        await s.execute(delete(CustomSkillModel).where(CustomSkillModel.id == skill_id))
    assert await versions_of(db, org_a, skill_id) == []
