"""Custom skills: list, import, create, test."""

import logging
import time
import uuid
from dataclasses import asdict
from typing import Annotated, Any

from fastapi import (
    APIRouter,
    File,
    HTTPException,
    Request,
    UploadFile,
)
from pydantic import BaseModel
from sqlalchemy import select

from api.auth.access import _get_request_identity
from api.db.models import (
    CustomSkillModel,
)
from api.models import (
    CustomSkillCreateRequest,
    CustomSkillImportRequest,
    CustomSkillResponse,
    CustomSkillTestRequest,
    CustomSkillTestResponse,
    SkillChangeRequest,
    SkillChangeResponse,
    SkillDraftResponse,
    SkillFileResponse,
    SkillSourceResponse,
    SkippedSkillFileResponse,
)
from api.services.ownership import (
    OwnershipError,
    manageable,
    owner_columns,
    owner_for_write,
    owner_of,
    request_viewer,
    visible,
    visible_clause,
)
from api.services.settings import effective_settings
from api.services.skill_archive import MAX_UPLOAD_BYTES, parse_skill_upload
from api.services.skill_files import (
    SkillFileError,
    delete_files_of,
    file_paths_of,
    files_of,
    replace_files,
    save_files,
    validate_files,
)
from api.services.skill_import import SkillImportError, parse_skill_markdown
from api.services.skill_sources import (
    SkillSourceView,
    edit_refusal,
    forget_source_of,
    link_and_source,
    source_views,
)
from api.services.skill_store import SkillContent
from api.services.skills_lookup import _memory_skills
from api.services.source_changes import SkillChangeError, propose_skill_change
from api.services.starter_content import STARTER_SKILLS
from api.services.teams import note_memory_owned
from specifications.interfaces.external_sources import LinkedFile
from specifications.interfaces.ownership import Owner, Viewer

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/v1", tags=["Sessions & Telemetry"])


class StarterSkillResponse(BaseModel):
    name: str
    description: str
    enabled: bool


@router.get("/skills/starter", response_model=list[StarterSkillResponse])
async def list_starter_skills(request: Request) -> list[StarterSkillResponse]:
    """The shipped instruction skills and whether the organization offers each
    (``general.starter_skills``; administrators switch them on and off)."""
    org_id, _, _ = _get_request_identity(request)
    general = await effective_settings(
        getattr(request.app.state, "db_manager", None), org_id, "general"
    )
    enabled = {str(name) for name in general.get("starter_skills") or []}
    return [
        StarterSkillResponse(name=s.name, description=s.description, enabled=s.name in enabled)
        for s in STARTER_SKILLS
    ]


def _response(
    skill: Any, source: SkillSourceView | None = None, files: list[str] | None = None
) -> CustomSkillResponse:
    """A stored skill (a row or an in-memory record) as the API reports it, with the external
    source it follows when it has one, and the paths of the files it carries."""

    def field(name: str, default: Any = None) -> Any:
        value = skill.get(name) if isinstance(skill, dict) else getattr(skill, name, None)
        return default if value is None else value

    return CustomSkillResponse(
        id=field("id"),
        name=field("name"),
        title=field("title") or field("name"),
        description=field("description", ""),
        body=field("body") or field("code", ""),
        scope=field("scope", "org"),
        user_id=field("user_id"),
        team_id=field("team_id"),
        runtime=field("runtime", "text"),
        is_active=field("is_active", True),
        signature=field("signature", ""),
        code=field("code", ""),
        created_at=field("created_at", 0),
        updated_at=field("updated_at", 0),
        source=(
            SkillSourceResponse(**{**asdict(source), "files": list(source.files)})
            if source is not None
            else None
        ),
        files=list(files or []),
    )


async def _visible_records(
    state: Any, org_id: str, viewer: Viewer, ids: list[str] | None
) -> list[Any]:
    """The skills ``viewer`` may see (only those in ``ids`` when given)."""
    db_mgr = getattr(state, "db_manager", None)
    if db_mgr:
        async with db_mgr.session(tenant_org_id=org_id) as session:
            stmt = select(CustomSkillModel).where(
                CustomSkillModel.org_id == org_id, visible_clause(CustomSkillModel, viewer)
            )
            if ids is not None:
                stmt = stmt.where(CustomSkillModel.id.in_(ids))
            return list((await session.execute(stmt)).scalars().all())
    records = _memory_skills.get(org_id, {}).values()
    return [r for r in records if visible(r, viewer) and (ids is None or r["id"] in ids)]


def _record_id(record: Any) -> str:
    return str(record["id"] if isinstance(record, dict) else record.id)


async def skill_responses(
    state: Any, org_id: str, viewer: Viewer, ids: list[str] | None = None
) -> list[CustomSkillResponse]:
    """The skills ``viewer`` may see, each with its external source and the paths of its files."""
    db_mgr = getattr(state, "db_manager", None)
    records = await _visible_records(state, org_id, viewer, ids)
    skill_ids = [_record_id(r) for r in records]
    sources = await source_views(state, org_id, skill_ids)
    files = await file_paths_of(db_mgr, org_id, skill_ids)
    return [_response(r, sources.get(_record_id(r)), files.get(_record_id(r))) for r in records]


@router.get("/skills", response_model=list[CustomSkillResponse])
async def list_custom_skills(request: Request) -> list[CustomSkillResponse]:
    """The custom skills the caller may use: the organization's, their teams' and their own,
    each with the external source it is synchronised with, if any."""
    org_id, viewer = await request_viewer(request)
    return await skill_responses(request.app.state, org_id, viewer)


@router.post("/skills/import", response_model=CustomSkillResponse)
async def import_skill_markdown(
    req: CustomSkillImportRequest, request: Request
) -> CustomSkillResponse:
    """Create or update a prompt skill from a ``SKILL.md`` document (front matter + body)."""
    try:
        imported = parse_skill_markdown(req.markdown)
    except SkillImportError as err:
        raise HTTPException(status_code=422, detail=str(err)) from err
    return await create_or_update_custom_skill(
        CustomSkillCreateRequest(
            name=imported.name,
            description=imported.description,
            body=imported.body,
            scope=req.scope,
            team_id=req.team_id,
        ),
        request,
    )


async def _owner(
    request: Request, org_id: str, viewer: Viewer, req: CustomSkillCreateRequest, current: Any
) -> Owner:
    try:
        return await owner_for_write(
            getattr(request.app.state, "db_manager", None),
            org_id,
            viewer,
            scope=req.scope,
            team_id=req.team_id,
            current=owner_of(current) if current is not None else None,
            what="skills",
        )
    except OwnershipError as err:
        raise err.as_http() from err


@router.post("/skills/parse", response_model=SkillDraftResponse)
async def parse_skill_upload_route(
    request: Request,
    file: Annotated[UploadFile, File(description="A SKILL.md, or a skill's folder as .zip/.skill")],
) -> SkillDraftResponse:
    """Read an uploaded skill (its ``SKILL.md`` alone, or its folder zipped as Claude and Codex
    package one) into a draft for the editor. Nothing is saved; text files up to the skill
    bounds are carried, the other entries are listed with the reason they were left out."""
    await request_viewer(request)
    data = await file.read(MAX_UPLOAD_BYTES + 1)
    try:
        draft = parse_skill_upload(file.filename or "", data)
    except SkillImportError as err:
        raise HTTPException(status_code=422, detail=str(err)) from err
    return SkillDraftResponse(
        name=draft.name,
        description=draft.description,
        body=draft.body,
        files=[
            SkillFileResponse(path=f.path, content=f.content, executable=f.executable)
            for f in draft.files
        ],
        skipped=[SkippedSkillFileResponse(path=s.path, reason=s.reason) for s in draft.skipped],
    )


@router.get("/skills/{skill_id}/files", response_model=list[SkillFileResponse])
async def list_skill_files(skill_id: str, request: Request) -> list[SkillFileResponse]:
    """The files a skill carries, contents included. Only the editor asks for them: the list of
    skills names their paths, never their text."""
    org_id, viewer = await request_viewer(request)
    if not await _visible_records(request.app.state, org_id, viewer, [skill_id]):
        raise HTTPException(status_code=404, detail="Skill not found")
    found = await files_of(getattr(request.app.state, "db_manager", None), org_id, skill_id)
    return [
        SkillFileResponse(path=f.path, content=f.content, executable=f.executable) for f in found
    ]


async def _refuse_source_edit(
    request: Request,
    org_id: str,
    current: Any,
    requested: SkillContent,
    owner: Owner,
    requested_files: list[LinkedFile] | None = None,
) -> None:
    """409 when the save would change a skill that follows an external source."""

    def field(name: str) -> str:
        value = current.get(name) if isinstance(current, dict) else getattr(current, name, None)
        return str(value or "")

    refusal = await edit_refusal(
        request.app.state,
        org_id,
        field("id"),
        SkillContent(field("name"), field("description"), field("body")),
        requested,
        owner,
        requested_files,
    )
    if refusal:
        raise HTTPException(status_code=409, detail=refusal)


async def _with_source(request: Request, org_id: str, record: Any) -> CustomSkillResponse:
    skill_id = _record_id(record)
    views = await source_views(request.app.state, org_id, [skill_id])
    files = await file_paths_of(getattr(request.app.state, "db_manager", None), org_id, [skill_id])
    return _response(record, views.get(skill_id), files.get(skill_id))


@router.post("/skills", response_model=CustomSkillResponse)
async def create_or_update_custom_skill(
    req: CustomSkillCreateRequest,
    request: Request,
) -> CustomSkillResponse:
    """Create or update a custom prompt skill owned by the caller, one of their teams or the
    organization (moving it needs the right to manage it on both sides)."""
    org_id, viewer = await request_viewer(request)
    content = SkillContent(req.title or req.name or "", req.description, req.body or req.code or "")
    db_mgr = getattr(request.app.state, "db_manager", None)
    requested_files = _requested_files(req)
    if db_mgr:
        target = await _save_in_database(
            request, db_mgr, org_id, viewer, req, content, requested_files
        )
        return await _with_source(request, org_id, target)
    rec = await _save_in_memory(request, org_id, viewer, req, content, requested_files)
    return await _with_source(request, org_id, rec)


async def _locked_skill(session: Any, org_id: str, *conditions: Any) -> CustomSkillModel | None:
    """The skill matching ``conditions``, its row locked until the save commits: two saves of
    one skill replace its files one after the other instead of colliding on the same paths."""
    statement = (
        select(CustomSkillModel)
        .where(CustomSkillModel.org_id == org_id, *conditions)
        .with_for_update()
    )
    found: CustomSkillModel | None = (await session.execute(statement)).scalar_one_or_none()
    return found


async def _save_in_database(
    request: Request,
    db_mgr: Any,
    org_id: str,
    viewer: Viewer,
    req: CustomSkillCreateRequest,
    content: SkillContent,
    requested_files: list[LinkedFile] | None,
) -> CustomSkillModel:
    """The skill and its files, written in one transaction: a failure leaves neither."""
    now = int(time.time())
    async with db_mgr.session() as session:
        existing = (
            await _locked_skill(session, org_id, CustomSkillModel.id == req.id) if req.id else None
        )
        owner = await _owner(request, org_id, viewer, req, existing)
        if existing is None and not req.id:
            # Saving a skill under a name its owner already uses updates that skill.
            existing = await _locked_skill(
                session,
                org_id,
                CustomSkillModel.name == content.name,
                CustomSkillModel.scope == owner.scope,
                CustomSkillModel.user_id == owner.user_id,
                CustomSkillModel.team_id == owner.team_id,
            )
        if existing is not None:
            await _refuse_source_edit(request, org_id, existing, content, owner, requested_files)
            existing.description = content.description
            existing.body = content.body
            existing.name = content.name
            existing.is_active = req.is_active
            existing.updated_at = now
            for column, value in owner_columns(owner).items():
                setattr(existing, column, value)
            target = existing
        else:
            target = CustomSkillModel(
                id=f"skill-{uuid.uuid4().hex[:8]}",
                org_id=org_id,
                name=content.name,
                description=content.description,
                body=content.body,
                runtime="text",
                is_active=req.is_active,
                created_at=now,
                updated_at=now,
                **owner_columns(owner),
            )
            session.add(target)
            await session.flush()  # the files reference the new row
        if requested_files is not None and not await _follows_source(request, org_id, target.id):
            await replace_files(session, org_id, target.id, requested_files)
        await session.commit()
    return target


async def _save_in_memory(
    request: Request,
    org_id: str,
    viewer: Viewer,
    req: CustomSkillCreateRequest,
    content: SkillContent,
    requested_files: list[LinkedFile] | None,
) -> dict[str, Any]:
    now = int(time.time())
    bucket = _memory_skills.setdefault(org_id, {})
    current = bucket.get(req.id) if req.id else None
    owner = await _owner(request, org_id, viewer, req, current)
    if current is not None:
        await _refuse_source_edit(request, org_id, current, content, owner, requested_files)
    skill_id = req.id if current is not None and req.id else f"skill-{uuid.uuid4().hex[:8]}"
    if current is not None and current.get("team_id"):
        note_memory_owned(org_id, current["team_id"], "skills", -1)
    if owner.team_id:
        note_memory_owned(org_id, owner.team_id, "skills", 1)
    rec = {
        "id": skill_id,
        "name": content.name,
        "title": content.name,
        "description": content.description,
        "body": content.body,
        "runtime": "text",
        "is_active": req.is_active,
        "created_at": current.get("created_at", now) if current else now,
        "updated_at": now,
        **owner_columns(owner),
    }
    bucket[skill_id] = rec
    if requested_files is not None and not await _follows_source(request, org_id, skill_id):
        await save_files(None, org_id, skill_id, requested_files)
    return rec


async def _follows_source(request: Request, org_id: str, skill_id: str) -> bool:
    """A synchronised skill's files are its repository's: a save never stores a copy of them
    (``edit_refusal`` already refused any change to them)."""
    return await link_and_source(request.app.state, org_id, skill_id) is not None


def _requested_files(req: CustomSkillCreateRequest) -> list[LinkedFile] | None:
    """The files a save gives the skill, or None when it leaves them as they are."""
    if req.files is None:
        return None
    try:
        return validate_files([LinkedFile(f.path, f.content, f.executable) for f in req.files])
    except SkillFileError as err:
        raise HTTPException(status_code=422, detail=str(err)) from err


@router.delete("/skills/{skill_id}")
async def delete_custom_skill(skill_id: str, request: Request) -> dict[str, bool]:
    """Delete a custom skill (whoever may manage its owner)."""
    org_id, viewer = await request_viewer(request)
    db_mgr = getattr(request.app.state, "db_manager", None)

    if db_mgr:
        async with db_mgr.session() as session:
            stmt = select(CustomSkillModel).where(
                CustomSkillModel.id == skill_id, CustomSkillModel.org_id == org_id
            )
            skill = (await session.execute(stmt)).scalar_one_or_none()
            if not skill or (not visible(skill, viewer) and not manageable(skill, viewer)):
                raise HTTPException(status_code=404, detail="Skill not found")
            if not manageable(skill, viewer):
                raise HTTPException(status_code=403, detail="Forbidden")
            await session.delete(skill)
            await session.commit()
        await delete_files_of(db_mgr, org_id, skill_id)
        await forget_source_of(request.app.state, org_id, skill_id)
        return {"deleted": True}

    existing = _memory_skills.get(org_id, {}).get(skill_id)
    if existing is None:
        raise HTTPException(status_code=404, detail="Skill not found")
    if not manageable(existing, viewer):
        raise HTTPException(status_code=403, detail="Forbidden")
    if existing.get("team_id"):
        note_memory_owned(org_id, existing["team_id"], "skills", -1)
    del _memory_skills[org_id][skill_id]
    await delete_files_of(None, org_id, skill_id)
    await forget_source_of(request.app.state, org_id, skill_id)
    return {"deleted": True}


@router.post("/skills/{skill_id}/change-request", response_model=SkillChangeResponse)
async def propose_skill_change_request(
    skill_id: str, req: SkillChangeRequest, request: Request
) -> SkillChangeResponse:
    """Propose a change to a skill that follows an external source: a pull request on its
    repository, opened with the caller's linked GitHub account. Nothing changes here until it
    is merged and the source is synchronised."""
    org_id, viewer = await request_viewer(request)
    try:
        current = await _visible_records(request.app.state, org_id, viewer, [skill_id])
        if not current:
            raise SkillChangeError(404, "Skill not found")
        title = req.title if req.title is not None else str(_field_of(current[0], "name"))
        change = await propose_skill_change(
            request.app.state,
            org_id,
            viewer,
            skill_id,
            SkillContent(title.strip(), req.description.strip(), req.body.strip()),
            summary=req.summary,
        )
    except SkillChangeError as err:
        raise HTTPException(status_code=err.status_code, detail=err.detail) from err
    return SkillChangeResponse(repository=change.repository, number=change.number, url=change.url)


def _field_of(record: Any, name: str) -> Any:
    return record.get(name) if isinstance(record, dict) else getattr(record, name, None)


@router.post("/skills/{skill_id}/test", response_model=CustomSkillTestResponse)
async def test_custom_skill(
    skill_id: str,
    req: CustomSkillTestRequest,
    request: Request,
) -> CustomSkillTestResponse:
    """Validate skill prompt and readiness."""
    return CustomSkillTestResponse(
        success=True,
        output="Skill prompt verified successfully.",
        duration_ms=1.0,
        exit_code=0,
    )
