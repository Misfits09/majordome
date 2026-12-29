"""The last versions of each skill, so a person can put one back.

A version is what a skill held just before something replaced it: a synchronisation, an import
over it, an edit, an approved proposal or a restore. The last ``MAX_VERSIONS`` are kept, with
their files. They live in PostgreSQL under forced RLS, or in process memory in development
without a database, and go with the skill.
"""

from __future__ import annotations

import time
import uuid
from dataclasses import asdict, dataclass, field, replace
from typing import Any

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from api.db.models import CustomSkillVersionModel
from api.services.external_sources import external_source_store
from api.services.skill_files import files_of, save_files
from api.services.skill_sources import link_and_source
from api.services.skill_store import SkillContent, SkillNameTaken, get_skill, save_skill
from specifications.interfaces.external_sources import ExternalSource, LinkedFile, SourceLink

MAX_VERSIONS = 5


@dataclass(frozen=True)
class SkillVersion:
    id: str
    skill_id: str
    name: str
    description: str
    body: str
    files: list[LinkedFile] = field(default_factory=list)
    commit: str = ""
    cause: str = "edit"
    created_at: int = 0


_memory_versions: dict[tuple[str, str], list[SkillVersion]] = {}


async def snapshot(
    db_mgr: Any, org_id: str, skill_id: str, *, commit: str = ""
) -> SkillVersion | None:
    """What the skill holds now, to hand to ``keep`` once a change has been saved."""
    skill = await get_skill(db_mgr, org_id, skill_id)
    if skill is None:
        return None
    return SkillVersion(
        id=f"skv_{uuid.uuid4().hex[:12]}",
        skill_id=skill_id,
        name=skill.name,
        description=skill.description,
        body=skill.body,
        files=await files_of(db_mgr, org_id, skill_id),
        commit=commit,
    )


def _content(version: SkillVersion) -> tuple[str, str, str, dict[str, tuple[str, bool]]]:
    files = {f.path: (f.content, f.executable) for f in version.files}
    return version.name, version.description, version.body, files


async def keep(db_mgr: Any, org_id: str, before: SkillVersion | None, cause: str) -> None:
    """Keep ``before`` as a version, unless the save that followed changed nothing. Taken
    before and kept after, so a refused or failed save leaves the history as it was."""
    if before is None:
        return
    after = await snapshot(db_mgr, org_id, before.skill_id)
    if after is None or _content(after) == _content(before):
        return
    await _store(db_mgr, org_id, replace(before, cause=cause, created_at=int(time.time())))


async def restore(state: Any, org_id: str, skill_id: str, version_id: str) -> bool:
    """Put a kept version back: its instructions and files, under the skill's owner and
    activation. A skill of a source stays linked, ``restored``, until its folder changes again.

    False when the skill keeps no such version."""
    db_mgr = getattr(state, "db_manager", None)
    version = next(
        (v for v in await versions_of(db_mgr, org_id, skill_id) if v.id == version_id), None
    )
    skill = await get_skill(db_mgr, org_id, skill_id)
    if version is None or skill is None:
        return False
    before = await snapshot(db_mgr, org_id, skill_id)
    content = SkillContent(version.name, version.description, version.body)
    try:
        await save_skill(db_mgr, org_id, skill.owner, content, skill_id=skill_id)
    except SkillNameTaken:  # another skill took the old name since: the current one stays
        await save_skill(
            db_mgr, org_id, skill.owner, replace(content, name=skill.name), skill_id=skill_id
        )
    found = await link_and_source(state, org_id, skill_id)
    if found is None:
        await save_files(db_mgr, org_id, skill_id, version.files)
    else:
        await external_source_store(db_mgr).save_link(_restored(*found, version))
    await keep(db_mgr, org_id, before, "restore")
    return True


def _restored(link: SourceLink, source: ExternalSource, version: SkillVersion) -> SourceLink:
    # The folder's state as last read is the one set aside: only a later change applies.
    entry = source.catalogue.entry(link.path) if source.catalogue else None
    return replace(
        link,
        files=list(version.files),
        status=link.status if link.status == "missing" else "restored",
        digest=entry.digest if entry else link.digest,
        problem="An earlier version was put back; the next change of its folder replaces it.",
    )


async def _store(db_mgr: Any, org_id: str, version: SkillVersion) -> None:
    if db_mgr is None:
        kept = _memory_versions.setdefault((org_id, version.skill_id), [])
        kept.insert(0, version)
        del kept[MAX_VERSIONS:]
        return
    model = CustomSkillVersionModel
    async with db_mgr.session(tenant_org_id=org_id) as db:
        db.add(
            model(
                id=version.id,
                org_id=org_id,
                skill_id=version.skill_id,
                position=time.time_ns(),
                name=version.name,
                description=version.description,
                body=version.body,
                files=[asdict(f) for f in version.files],
                commit=version.commit,
                cause=version.cause,
                created_at=version.created_at,
            )
        )
        await db.flush()
        newest = (
            select(model.id)
            .where(model.org_id == org_id, model.skill_id == version.skill_id)
            .order_by(model.position.desc())
            .limit(MAX_VERSIONS)
        )
        await db.execute(
            delete(model).where(
                model.org_id == org_id,
                model.skill_id == version.skill_id,
                model.id.not_in(newest),
            )
        )


def _from_row(row: CustomSkillVersionModel) -> SkillVersion:
    return SkillVersion(
        id=row.id,
        skill_id=row.skill_id,
        name=row.name,
        description=row.description,
        body=row.body,
        files=[
            LinkedFile(
                str(f.get("path") or ""), str(f.get("content") or ""), bool(f.get("executable"))
            )
            for f in row.files or []
        ],
        commit=row.commit,
        cause=row.cause,
        created_at=row.created_at,
    )


async def versions_of(db_mgr: Any, org_id: str, skill_id: str) -> list[SkillVersion]:
    """The kept versions of a skill, the latest first."""
    if db_mgr is None:
        return list(_memory_versions.get((org_id, skill_id), ()))
    statement = (
        select(CustomSkillVersionModel)
        .where(
            CustomSkillVersionModel.org_id == org_id, CustomSkillVersionModel.skill_id == skill_id
        )
        .order_by(CustomSkillVersionModel.position.desc())
    )
    async with db_mgr.session(tenant_org_id=org_id) as db:
        return [_from_row(row) for row in (await db.execute(statement)).scalars().all()]


def forget_versions(org_id: str, skill_id: str) -> None:
    """In memory only: a database deletes them with the skill's row."""
    _memory_versions.pop((org_id, skill_id), None)


async def forget_history_in(db: AsyncSession, org_id: str, skill_id: str) -> None:
    """Drop the kept versions within the caller's transaction."""
    model = CustomSkillVersionModel
    await db.execute(delete(model).where(model.org_id == org_id, model.skill_id == skill_id))
