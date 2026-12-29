"""Importing skills from an external source, and keeping them in step with its repository.

Reading a source refreshes its catalogue (only when its branch moved, unless forced; a source
pinned to a commit never moves). Importing copies the chosen entries into skills of one owner,
each with a link to its folder; a skill of that owner with the same name is a conflict, unless the
person chose to merge it, in which case the repository wins. Synchronising updates every linked
skill whose folder changed, follows one whose folder moved, deactivates and flags the ones whose
folder is gone, and leaves the others alone.

One entry's trouble is its own: content the platform does not accept marks that skill
``invalid``; anything else (the repository could not be read now, an unexpected failure) leaves
the skill as it was, is said on the source and is tried again. What a skill held before a change
is kept (``skill_versions``).
"""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from dataclasses import dataclass, field, replace
from typing import Any

from api.services.audit import AuditService
from api.services.external_sources import external_source_store
from api.services.skill_files import MAX_PATH_CHARS, save_files
from api.services.skill_import import SkillImportError, parse_skill_markdown
from api.services.skill_store import (
    SkillContent,
    SkillNameTaken,
    StoredSkill,
    get_skill,
    save_skill,
    set_active,
    skills_named,
)
from api.services.skill_versions import keep, snapshot
from api.services.source_access import source_access
from api.services.source_catalogue import (
    READ_CONCURRENCY,
    SkillFolder,
    build_catalogue,
    read_text,
    skill_folders,
    storable,
)
from specifications.interfaces.external_sources import (
    Catalogue,
    CatalogueEntry,
    ExternalSource,
    LinkedFile,
    SourceContentError,
    SourceLink,
    SourceReaderProtocol,
    SourceReadError,
)
from specifications.interfaces.ownership import Owner

logger = logging.getLogger(__name__)

SKILL_KIND = "skill"
_RETRY = "Not updated yet: "
# What a source's error and an audit entry say at most.
MAX_NAMED = 10
MAX_ERROR_CHARS = 1000


class SourceImportError(ValueError):
    """A selection that cannot be imported; the message says why (HTTP 422)."""


@dataclass(frozen=True)
class EntryContent:
    """A skill as its folder holds it at one commit."""

    skill: SkillContent
    files: list[LinkedFile]
    # Files of the folder that were not carried (not text, too large), and why.
    skipped: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class ImportConflict:
    path: str
    name: str
    skill_id: str


@dataclass
class ImportOutcome:
    imported: list[StoredSkill] = field(default_factory=list)
    conflicts: list[ImportConflict] = field(default_factory=list)


@dataclass
class SyncOutcome:
    commit: str = ""
    updated: int = 0
    missing: int = 0
    invalid: int = 0
    unchanged: int = 0
    error: str = ""
    # The names of the skills this synchronisation changed, by what happened to them.
    changes: dict[str, list[str]] = field(default_factory=dict)
    # The skills that could not be updated now, with the reason; they are tried again.
    deferred: list[str] = field(default_factory=list)

    def note(self, kind: str, name: str) -> None:
        self.changes.setdefault(kind, []).append(name)


# -- reading -----------------------------------------------------------------------------------


async def _carried_file(
    reader: SourceReaderProtocol, folder: SkillFolder, index: int
) -> LinkedFile | str:
    """A file of the folder, or why it is left out. ``SourceReadError`` when it could not be
    read now: the folder is then not read at all, rather than carried without it."""
    file = folder.files[index]
    path = folder.relative(file)
    if file.symlink:
        return f"{path}: a symbolic link."
    if len(path) > MAX_PATH_CHARS:
        return f"{path[:80]}…: its path is too long."
    try:
        return LinkedFile(path, await read_text(reader, file), file.executable)
    except SourceContentError as err:
        return f"{path}: {err}"


async def read_entry(reader: SourceReaderProtocol, folder: SkillFolder) -> EntryContent:
    """The skill a folder holds: ``SKILL.md`` parsed, its text files carried along."""
    if folder.document.symlink:
        raise SourceContentError(f"{folder.path}/SKILL.md is a symbolic link.")
    try:
        parsed = parse_skill_markdown(await read_text(reader, folder.document))
    except SkillImportError as err:
        raise SourceContentError(f"{folder.path}/SKILL.md: {err}") from err
    limit = asyncio.Semaphore(READ_CONCURRENCY)

    async def carry(index: int) -> LinkedFile | str:
        async with limit:
            return await _carried_file(reader, folder, index)

    results = await asyncio.gather(*(carry(i) for i in range(len(folder.files))))
    return EntryContent(
        skill=SkillContent(parsed.name, parsed.description, parsed.body),
        files=[r for r in results if isinstance(r, LinkedFile)],
        skipped=[storable(r) for r in results if isinstance(r, str)],
    )


def _skipped_note(content: EntryContent) -> str:
    return ("Not carried: " + "; ".join(content.skipped)) if content.skipped else ""


async def _reader_of(
    state: Any, source: ExternalSource
) -> tuple[ExternalSource, SourceReaderProtocol]:
    """The source under the name the forge gives its repository now, and a reader on it.

    A renamed repository is followed; another one that took the connected one's name is not."""
    access = source_access(state)
    reader = await access.reader(source)
    identity = await reader.identity()
    if source.repository_id and identity.id and identity.id != source.repository_id:
        raise SourceReadError(
            f"{source.repository} is now another repository than the one connected. "
            "If that is intended, disconnect this source and connect the new one."
        )
    known = replace(source, repository_id=identity.id or source.repository_id)
    if identity.full_name.lower() == source.repository.lower():
        return known, reader
    renamed = replace(known, repository=identity.full_name)
    await AuditService(getattr(state, "db_manager", None)).record(
        "external_source.renamed",
        org_id=source.org_id,
        result_summary=f"{source.repository} is now {identity.full_name}",
        metadata={"source_id": source.id, "from": source.repository, "to": identity.full_name},
    )
    # A new reader: the credential may be limited by repository name.
    return renamed, await access.reader(renamed)


def _stale(catalogue: Catalogue | None, commit: str) -> bool:
    return (
        catalogue is None
        or catalogue.commit != commit
        or any(entry.unread for entry in catalogue.entries)
    )


async def refresh_catalogue(
    state: Any, source: ExternalSource, *, force: bool = False
) -> tuple[ExternalSource, SourceReaderProtocol, dict[str, SkillFolder] | None]:
    """Read the source's ref; rebuild the catalogue when it moved, when part of it could not be
    read last time, or with ``force``.

    Returns the updated source, the reader and the folders of the commit when they were listed.
    ``SourceReadError`` propagates; the caller records it on the source."""
    renamed_from = source.repository
    source, reader = await _reader_of(state, source)
    commit = await reader.resolve(source.ref)
    folders: dict[str, SkillFolder] | None = None
    catalogue = source.catalogue
    if force or catalogue is None or _stale(catalogue, commit):
        store = external_source_store(getattr(state, "db_manager", None))
        linked = {link.path for link in await store.links_of_source(source.org_id, source.id)}
        catalogue, folders = await build_catalogue(reader, commit, catalogue, keep=linked)
    if source.repository != renamed_from:
        note = f"The repository {renamed_from} was renamed to {source.repository}."
        catalogue = replace(catalogue, notes=(note, *catalogue.notes))
    now = int(time.time())
    updated = replace(
        source,
        catalogue=catalogue,
        last_commit=commit,
        last_synced_at=now,
        status="ok",
        last_error="",
        updated_at=now,
    )
    return updated, reader, folders


async def _folders_of(
    reader: SourceReaderProtocol, commit: str, folders: dict[str, SkillFolder] | None
) -> dict[str, SkillFolder]:
    return folders if folders is not None else skill_folders(await reader.list_files(commit))


# -- importing -------------------------------------------------------------------------------


def _entries(source: ExternalSource, paths: list[str]) -> list[CatalogueEntry]:
    catalogue = source.catalogue
    if catalogue is None:
        raise SourceImportError("This source has not been read yet; synchronise it first.")
    if not paths:
        raise SourceImportError("Choose at least one skill to import.")
    entries: list[CatalogueEntry] = []
    for path in dict.fromkeys(paths):
        entry = catalogue.entry(path)
        if entry is None:
            raise SourceImportError(f"'{path}' is not a skill of this source.")
        if entry.problem:
            raise SourceImportError(f"'{entry.name}' cannot be imported: {entry.problem}")
        entries.append(entry)
    names = [e.name for e in entries]
    if duplicate := next((n for n in names if names.count(n) > 1), None):
        raise SourceImportError(f"Two of the chosen skills are named '{duplicate}'; choose one.")
    return entries


def _conflicts(
    source: ExternalSource,
    entries: list[CatalogueEntry],
    existing: dict[str, StoredSkill],
    links: dict[str, SourceLink],
    merge: set[str],
) -> list[ImportConflict]:
    conflicts: list[ImportConflict] = []
    for entry in entries:
        skill = existing.get(entry.name)
        if skill is None or entry.path in merge:
            continue
        link = links.get(skill.id)
        if link is not None and link.source_id == source.id and link.path == entry.path:
            continue  # importing it again refreshes it
        conflicts.append(ImportConflict(entry.path, entry.name, skill.id))
    return conflicts


def _link_for(
    source: ExternalSource, entry: CatalogueEntry, skill_id: str, content: EntryContent
) -> SourceLink:
    return SourceLink(
        id=f"lnk_{uuid.uuid4().hex[:12]}",
        org_id=source.org_id,
        source_id=source.id,
        kind=SKILL_KIND,
        object_id=skill_id,
        path=entry.path,
        plugin=entry.plugins[0] if entry.plugins else None,
        commit=source.last_commit,
        document_id=entry.document_id,
        digest=entry.digest,
        status="synced",
        problem=_skipped_note(content),
        files=content.files,
    )


async def import_entries(
    state: Any,
    source: ExternalSource,
    paths: list[str],
    owner: Owner,
    *,
    merge: list[str],
    actor_user_id: str,
) -> ImportOutcome:
    """Copy the entries at ``paths`` into skills of ``owner`` (nothing when any conflicts)."""
    db_mgr = getattr(state, "db_manager", None)
    store = external_source_store(db_mgr)
    entries = _entries(source, paths)
    existing = await skills_named(db_mgr, source.org_id, owner, [e.name for e in entries])
    links = await store.links_of_objects(
        source.org_id, SKILL_KIND, [s.id for s in existing.values()]
    )
    conflicts = _conflicts(source, entries, existing, links, set(merge))
    if conflicts:
        return ImportOutcome(conflicts=conflicts)
    reader = await source_access(state).reader(source)
    folders = await _folders_of(reader, source.last_commit, None)
    # Everything is read before anything is saved: a failure imports nothing.
    contents: list[EntryContent] = []
    for entry in entries:
        folder = folders.get(entry.path)
        if folder is None:
            raise SourceReadError(f"'{entry.path}' left the repository; synchronise the source.")
        contents.append(await read_entry(reader, folder))
    outcome = ImportOutcome()
    for entry, content in zip(entries, contents, strict=True):
        current = existing.get(entry.name)
        before = await snapshot(db_mgr, source.org_id, current.id) if current else None
        link = links.get(current.id) if current else None
        back = link is not None and link.deactivated_by_sync
        skill = await _import_one(db_mgr, source, owner, content, current, back)
        await store.save_link(_link_for(source, entry, skill.id, content))
        await keep(db_mgr, source.org_id, before, "import")
        outcome.imported.append(skill)
    await AuditService(db_mgr).record(
        "external_source.imported",
        org_id=source.org_id,
        actor_user_id=actor_user_id,
        result_summary=f"{len(outcome.imported)} skill(s) from {source.repository}",
        metadata={"source_id": source.id, "paths": [e.path for e in entries]},
    )
    return outcome


async def _import_one(
    db_mgr: Any,
    source: ExternalSource,
    owner: Owner,
    content: EntryContent,
    current: StoredSkill | None,
    back: bool,
) -> StoredSkill:
    """``back``: the synchronisation had switched ``current`` off, so the import switches it on."""
    try:
        skill = await save_skill(
            db_mgr,
            source.org_id,
            owner,
            content.skill,
            skill_id=current.id if current else None,
            is_active=True if back else None,
        )
    except SkillNameTaken as err:  # another import or a save got there first
        raise SourceImportError(f"{err} Try the import again.") from err
    # The skill's files are now the repository's: none written here may outlive the link.
    await save_files(db_mgr, source.org_id, skill.id, [])
    return skill


# -- synchronising ---------------------------------------------------------------------------


async def _apply_entry(
    db_mgr: Any,
    reader: SourceReaderProtocol,
    link: SourceLink,
    skill: StoredSkill,
    entry: CatalogueEntry,
    folder: SkillFolder,
    commit: str,
) -> SourceLink:
    content = await read_entry(reader, folder)
    name, rename_problem = await _rename(db_mgr, link.org_id, skill, content.skill.name)
    wanted = replace(content.skill, name=name)
    back = link.deactivated_by_sync  # whatever it went through since: missing, then broken
    await save_skill(
        db_mgr,
        link.org_id,
        skill.owner,
        wanted,
        skill_id=skill.id,
        is_active=True if back else None,
    )
    problems = [p for p in (rename_problem, _skipped_note(content)) if p]
    return replace(
        link,
        commit=commit,
        document_id=entry.document_id,
        digest=entry.digest,
        plugin=entry.plugins[0] if entry.plugins else link.plugin,
        status="synced",
        problem=" ".join(problems),
        files=content.files,
        deactivated_by_sync=False,
    )


async def _rename(db_mgr: Any, org_id: str, skill: StoredSkill, wanted: str) -> tuple[str, str]:
    if wanted == skill.name:
        return wanted, ""
    taken = await skills_named(db_mgr, org_id, skill.owner, [wanted])
    if wanted in taken:
        return (
            skill.name,
            f"Renamed '{wanted}' in the repository, but another skill here has that name.",
        )
    return wanted, ""


@dataclass
class _Run:
    """One synchronisation of a source's linked skills."""

    db_mgr: Any
    reader: SourceReaderProtocol
    source: ExternalSource
    before: Catalogue | None
    folders: dict[str, SkillFolder]
    links: list[SourceLink]
    skills: dict[str, StoredSkill]
    outcome: SyncOutcome


def _present(run: _Run, path: str) -> CatalogueEntry | None:
    catalogue = run.source.catalogue
    assert catalogue is not None
    return catalogue.entry(path) if path in run.folders else None


def _known_paths(run: _Run) -> set[str]:
    """The folders the last synchronisation could read: any other one is new to this one."""
    return {e.path for e in run.before.entries if not e.unread} if run.before else set()


def _moved_to(run: _Run, link: SourceLink, skill: StoredSkill) -> CatalogueEntry | None:
    """The one folder ``link``'s skill moved to: the same content, else the same name in a
    folder that is new. None when no folder or several could be it."""
    catalogue = run.source.catalogue
    assert catalogue is not None
    taken = {
        other.path
        for other in run.links
        if other.object_id in run.skills and run.skills[other.object_id].owner == skill.owner
    }
    free = [e for e in catalogue.entries if e.path not in taken and not (e.problem or e.unread)]
    if same := [e for e in free if e.digest == link.digest]:
        return same[0] if len(same) == 1 else None
    old = run.before.entry(link.path) if run.before else None
    name = old.name if old else skill.name
    known = _known_paths(run)
    named = [e for e in free if e.name == name and e.path not in known]
    return named[0] if len(named) == 1 else None


def _followed(run: _Run, link: SourceLink, skill: StoredSkill) -> SourceLink:
    """``link`` at the folder its skill moved to, when that is clear. It is kept there even if
    the folder cannot be read now."""
    if _present(run, link.path) is not None:
        return link
    entry = _moved_to(run, link, skill)
    if entry is None or entry.path not in run.folders:
        return link
    run.outcome.note("moved", skill.name)
    return replace(link, path=entry.path)


def _may_be_unread(run: _Run) -> bool:
    """A new folder could not be read: it may be where a skill that seems gone went."""
    catalogue = run.source.catalogue
    assert catalogue is not None
    known = _known_paths(run)
    return any(e.unread and e.path not in known for e in catalogue.entries)


async def _gone(run: _Run, link: SourceLink, skill: StoredSkill) -> SourceLink:
    run.outcome.missing += 1
    if link.status == "missing":
        return replace(link, commit=run.source.last_commit)
    switched_off = skill.is_active
    if switched_off:
        await set_active(run.db_mgr, run.source.org_id, skill.id, False)
    run.outcome.note("missing", skill.name)
    return replace(
        link,
        status="missing",
        commit=run.source.last_commit,
        problem=f"'{link.path}' is no longer in {run.source.repository} ({run.source.ref}).",
        deactivated_by_sync=switched_off or link.deactivated_by_sync,
    )


def _invalid(run: _Run, link: SourceLink, name: str, problem: str) -> SourceLink:
    run.outcome.invalid += 1
    if link.status != "invalid":
        run.outcome.note("invalid", name)
    return replace(link, status="invalid", commit=run.source.last_commit, problem=storable(problem))


def _later(run: _Run, link: SourceLink, name: str, reason: str) -> SourceLink:
    """The link as it was, so the next synchronisation tries it again."""
    run.outcome.deferred.append(f"{name}: {reason}")
    commit = "" if link.commit == run.source.last_commit else link.commit
    return replace(link, commit=commit, problem=storable(_RETRY + reason))


async def _sync_link(run: _Run, link: SourceLink, skill: StoredSkill) -> SourceLink:
    """The link after this commit."""
    entry = _present(run, link.path)
    if entry is None:
        if _may_be_unread(run):
            return _later(run, link, skill.name, "a new folder, perhaps its own, was not read.")
        return await _gone(run, link, skill)
    if entry.unread:
        return _later(run, link, skill.name, entry.problem)
    if entry.problem:
        return _invalid(run, link, skill.name, entry.problem)
    if entry.digest == link.digest and link.status in ("synced", "restored"):
        run.outcome.unchanged += 1
        problem = "" if link.problem.startswith(_RETRY) else link.problem
        return replace(link, commit=run.source.last_commit, problem=problem)
    after = await _apply_entry(
        run.db_mgr,
        run.reader,
        link,
        skill,
        entry,
        run.folders[entry.path],
        run.source.last_commit,
    )
    run.outcome.updated += 1
    run.outcome.note("updated", skill.name)
    return after


async def _sync_one(run: _Run, link: SourceLink) -> None:
    """Bring one linked skill in step; whatever fails is that skill's alone."""
    store = external_source_store(run.db_mgr)
    skill = run.skills.get(link.object_id)
    name = skill.name if skill else link.path
    try:
        if skill is None:
            await store.delete_link(run.source.org_id, SKILL_KIND, link.object_id)
            return
        link = _followed(run, link, skill)
        before = await snapshot(run.db_mgr, run.source.org_id, skill.id, commit=link.commit)
        try:
            after = await _sync_link(run, link, skill)
        except SourceContentError as err:
            after = _invalid(run, link, name, str(err))
        except SourceReadError as err:
            after = _later(run, link, name, str(err))
        await store.save_link(after)
        await keep(run.db_mgr, run.source.org_id, before, "sync")
    except Exception as err:
        logger.exception("Skill %s of source %s could not be updated", name, run.source.id)
        reason = f"an unexpected failure ({type(err).__name__})."
        await store.save_link(_later(run, link, name, reason))


async def _sync_links(
    run_reader: SourceReaderProtocol,
    db_mgr: Any,
    source: ExternalSource,
    before: Catalogue | None,
    folders: dict[str, SkillFolder] | None,
    outcome: SyncOutcome,
) -> None:
    links = await external_source_store(db_mgr).links_of_source(source.org_id, source.id)
    if not links or (folders is None and all(k.commit == source.last_commit for k in links)):
        outcome.unchanged = len(links)
        return
    skills: dict[str, StoredSkill] = {}
    for link in links:
        if (skill := await get_skill(db_mgr, source.org_id, link.object_id)) is not None:
            skills[link.object_id] = skill
    every = await _folders_of(run_reader, source.last_commit, folders)
    run = _Run(db_mgr, run_reader, source, before, every, links, skills, outcome)
    for link in links:
        await _sync_one(run, link)


def _bounded(items: list[str]) -> str:
    more = len(items) - MAX_NAMED
    return "; ".join(items[:MAX_NAMED]) + (f"; and {more} more" if more > 0 else "")


async def record_failure(db_mgr: Any, source: ExternalSource, problem: str) -> None:
    """Say on the source why it is not in step, keeping what was last read."""
    store = external_source_store(db_mgr)
    stored = await store.get_source(source.org_id, source.id) or source
    await store.record_read(
        replace(
            stored,
            status="error",
            last_error=storable(problem)[:MAX_ERROR_CHARS],
            updated_at=int(time.time()),
        )
    )


async def _synchronise(state: Any, source: ExternalSource, force: bool) -> SyncOutcome:
    db_mgr = getattr(state, "db_manager", None)
    refreshed, reader, folders = await refresh_catalogue(state, source, force=force)
    outcome = SyncOutcome(commit=refreshed.last_commit)
    await _sync_links(reader, db_mgr, refreshed, source.catalogue, folders, outcome)
    # Recorded last: a synchronisation cut short still finds the moved folders new.
    await external_source_store(db_mgr).record_read(refreshed)
    if outcome.deferred:
        outcome.error = (
            f"{len(outcome.deferred)} skill(s) could not be updated and are tried again: "
            f"{_bounded(outcome.deferred)}"
        )
        await record_failure(db_mgr, refreshed, outcome.error)
    await _audit_sync(db_mgr, refreshed, outcome)
    return outcome


async def synchronise(state: Any, source: ExternalSource, *, force: bool = False) -> SyncOutcome:
    """Read the source and bring every skill imported from it in step (see the module). A
    failure is recorded on the source, never raised."""
    try:
        return await _synchronise(state, source, force)
    except SourceReadError as err:
        problem = str(err)
    except Exception as err:
        logger.exception("Source %s could not be synchronised", source.id)
        problem = f"The synchronisation failed unexpectedly ({type(err).__name__})."
    await record_failure(getattr(state, "db_manager", None), source, problem)
    return SyncOutcome(error=problem)


async def _audit_sync(db_mgr: Any, source: ExternalSource, outcome: SyncOutcome) -> None:
    """Who changed, by name: the trace of what a push did to the organization's skills."""
    if not outcome.changes:
        return
    said = ", ".join(
        f"{kind}: {_bounded(names)}" for kind, names in sorted(outcome.changes.items())
    )
    await AuditService(db_mgr).record(
        "external_source.synced",
        org_id=source.org_id,
        result_summary=f"{source.repository}@{outcome.commit[:7]}: {said}",
        metadata={"source_id": source.id, "commit": outcome.commit, **outcome.changes},
    )
