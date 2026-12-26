"""Finding the custom skills a member may see (in memory or in the database)."""

import logging
import time
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from api.db.models import CustomSkillFileModel, CustomSkillModel
from api.services.ownership import visible, visible_clause
from api.services.settings import effective_settings
from api.services.starter_content import starter_skill
from api.services.teams import turn_viewer
from specifications.interfaces.external_sources import LinkedFile

logger = logging.getLogger(__name__)


# ============================================================================
# CUSTOM PYTHON SKILLS REST API
# ============================================================================

# Without a database (development only) skills live in process memory, keyed by organization so
# one tenant can never list or delete another's.
_memory_skills: dict[str, dict[str, dict[str, Any]]] = {}
# The files each of those skills carries, keyed the same way (the database holds them in
# ``custom_skill_files``).
_memory_skill_files: dict[str, dict[str, list[LinkedFile]]] = {}


async def replace_files(
    session: AsyncSession, org_id: str, skill_id: str, files: list[LinkedFile]
) -> None:
    """Replace the files of a skill inside the caller's transaction, so the skill and its files
    are saved together or not at all (validate them first)."""
    now = int(time.time())
    await session.execute(
        delete(CustomSkillFileModel).where(
            CustomSkillFileModel.org_id == org_id, CustomSkillFileModel.skill_id == skill_id
        )
    )
    session.add_all(
        CustomSkillFileModel(
            skill_id=skill_id,
            path=file.path,
            org_id=org_id,
            content=file.content,
            executable=file.executable,
            updated_at=now,
        )
        for file in files
    )


@dataclass(frozen=True)
class _VisibleSkill:
    id: str
    runtime: str
    code: str
    body: str


async def _find_visible_skill(
    db_mgr: Any,
    org_id: str,
    user_id: str,
    name: str,
    allowed_ids: Sequence[str] = (),
    agent_team_id: str | None = None,
) -> _VisibleSkill | None:
    """The org-wide skill, or the caller's own, with this name (never another member's).

    A persona that lists skills may run only those; "not attached" looks exactly like
    "does not exist" so a restricted persona cannot be used to probe which skills exist.
    """
    skill = await _lookup_visible_skill(db_mgr, org_id, user_id, name, agent_team_id)
    if skill is None:
        skill = await _starter(db_mgr, org_id, name)
    if skill is not None and allowed_ids and skill.id not in allowed_ids:
        return None
    return skill


def starter_id(name: str) -> str:
    """The id a starter skill is listed and attached under (no row exists for it)."""
    return f"starter:{name}"


async def _enabled_starters(db_mgr: Any, org_id: str) -> list[str]:
    general = await effective_settings(db_mgr, org_id, "general")
    return [str(name) for name in general.get("starter_skills") or []]


async def _starter(db_mgr: Any, org_id: str, name: str) -> _VisibleSkill | None:
    found = starter_skill(name, await _enabled_starters(db_mgr, org_id))
    if found is None:
        return None
    return _VisibleSkill(starter_id(found.name), "text", "", found.body)


async def _lookup_visible_skill(
    db_mgr: Any, org_id: str, user_id: str, name: str, agent_team_id: str | None
) -> _VisibleSkill | None:
    viewer = await turn_viewer(db_mgr, org_id, user_id, agent_team_id)
    if db_mgr is not None:
        async with db_mgr.session(tenant_org_id=org_id) as session:
            result = await session.execute(
                select(CustomSkillModel).where(
                    CustomSkillModel.org_id == org_id,
                    CustomSkillModel.name == name,
                    CustomSkillModel.is_active.is_(True),
                    visible_clause(CustomSkillModel, viewer),
                )
            )
            row = result.scalars().first()
            if row is None:
                return None
            return _VisibleSkill(row.id, row.runtime or "text", row.code or "", row.body or "")
    for skill_id, record in _memory_skills.get(org_id, {}).items():
        if record["name"] == name and record.get("is_active", True) and visible(record, viewer):
            return _VisibleSkill(
                skill_id,
                record.get("runtime", "text"),
                record.get("code", ""),
                record.get("body", ""),
            )
    return None


async def list_visible_skills(
    db_mgr: Any,
    org_id: str,
    user_id: str,
    allowed_ids: Sequence[str] = (),
    agent_team_id: str | None = None,
) -> list[tuple[str, str]]:
    """``(name, description)`` of every skill the member may use, in name order.

    Same visibility as ``_find_visible_skill``: organization skills, the caller's teams', the
    agent's team's and their own, narrowed
    to the persona's list when it has one. The agent can only run what it knows by name.
    """
    found: dict[str, tuple[str, str]] = {}
    viewer = await turn_viewer(db_mgr, org_id, user_id, agent_team_id)
    if db_mgr is not None:
        async with db_mgr.session(tenant_org_id=org_id) as session:
            result = await session.execute(
                select(CustomSkillModel).where(
                    CustomSkillModel.org_id == org_id,
                    CustomSkillModel.is_active.is_(True),
                    visible_clause(CustomSkillModel, viewer),
                )
            )
            for row in result.scalars():
                found[row.id] = (row.name, row.description or "")
    else:
        for skill_id, record in _memory_skills.get(org_id, {}).items():
            if record.get("is_active", True) and visible(record, viewer):
                found[skill_id] = (record["name"], record.get("description", ""))
    taken = {name for name, _ in found.values()}
    for name in await _enabled_starters(db_mgr, org_id):
        starter = starter_skill(name, (name,))
        if starter is not None and name not in taken:
            found[starter_id(name)] = (name, starter.description)
    return sorted(
        (entry for skill_id, entry in found.items() if not allowed_ids or skill_id in allowed_ids)
    )
