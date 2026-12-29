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
    """The skill the caller runs under this name (never another member's). Of several, their
    own wins over a team's (the agent's team first) and a team's over the organization's.

    A persona that lists skills may run only those, so the list applies before the order;
    "not attached" looks exactly like "does not exist" so a restricted persona cannot be used
    to probe which skills exist.
    """
    skill = await _lookup_visible_skill(db_mgr, org_id, user_id, name, allowed_ids, agent_team_id)
    if skill is None:
        skill = await _starter(db_mgr, org_id, name)
        if skill is not None and allowed_ids and skill.id not in allowed_ids:
            return None
    return skill


_SCOPE_RANK = {"user": 0, "team": 1, "org": 2}


def precedence(record: Any, skill_id: str, agent_team_id: str | None) -> tuple[int, int, int, str]:
    """The order between skills of one name; the smallest is the one used."""

    def field(name: str) -> Any:
        return record.get(name) if isinstance(record, dict) else getattr(record, name, None)

    scope = str(field("scope") or "org")
    other_team = scope == "team" and field("team_id") != agent_team_id
    return _SCOPE_RANK.get(scope, 2), int(other_team), int(field("created_at") or 0), skill_id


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


async def _active_skills(
    db_mgr: Any,
    org_id: str,
    user_id: str,
    agent_team_id: str | None,
    name: str | None = None,
) -> list[tuple[str, Any]]:
    """``(id, row or record)`` of every active skill the member sees (of one name if given),
    the preferred one of each name first."""
    viewer = await turn_viewer(db_mgr, org_id, user_id, agent_team_id)
    found: list[tuple[str, Any]] = []
    if db_mgr is not None:
        statement = select(CustomSkillModel).where(
            CustomSkillModel.org_id == org_id,
            CustomSkillModel.is_active.is_(True),
            visible_clause(CustomSkillModel, viewer),
        )
        if name is not None:
            statement = statement.where(CustomSkillModel.name == name)
        async with db_mgr.session(tenant_org_id=org_id) as session:
            found = [(row.id, row) for row in (await session.execute(statement)).scalars()]
    else:
        found = [
            (skill_id, record)
            for skill_id, record in _memory_skills.get(org_id, {}).items()
            if record.get("is_active", True)
            and visible(record, viewer)
            and (name is None or record["name"] == name)
        ]
    return sorted(found, key=lambda item: precedence(item[1], item[0], agent_team_id))


async def _lookup_visible_skill(
    db_mgr: Any,
    org_id: str,
    user_id: str,
    name: str,
    allowed_ids: Sequence[str],
    agent_team_id: str | None,
) -> _VisibleSkill | None:
    for skill_id, row in await _active_skills(db_mgr, org_id, user_id, agent_team_id, name):
        if allowed_ids and skill_id not in allowed_ids:
            continue
        if isinstance(row, dict):
            runtime, code, body = row.get("runtime"), row.get("code"), row.get("body")
        else:
            runtime, code, body = row.runtime, row.code, row.body
        return _VisibleSkill(skill_id, runtime or "text", code or "", body or "")
    return None


async def list_visible_skills(
    db_mgr: Any,
    org_id: str,
    user_id: str,
    allowed_ids: Sequence[str] = (),
    agent_team_id: str | None = None,
) -> list[tuple[str, str]]:
    """``(name, description)`` of every skill the member may use, one per name, in name order.

    Same visibility and order as ``_find_visible_skill``: the agent can only run what it knows
    by name, so what is listed is what a name loads.
    """
    found: dict[str, str] = {}
    for skill_id, row in await _active_skills(db_mgr, org_id, user_id, agent_team_id):
        if allowed_ids and skill_id not in allowed_ids:
            continue
        if isinstance(row, dict):
            found.setdefault(row["name"], row.get("description", ""))
        else:
            found.setdefault(row.name, row.description or "")
    for name in await _enabled_starters(db_mgr, org_id):
        starter = starter_skill(name, (name,))
        if starter is not None and (not allowed_ids or starter_id(name) in allowed_ids):
            found.setdefault(name, starter.description)
    return sorted(found.items())
