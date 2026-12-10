"""The files a skill carries (scripts, references), where the agent finds them.

A skill brings files whatever its origin: the folder of the entry it was imported from, or the
files a person attached where it was written. When the agent loads the skill, they are written
under ``/workspace/.majordome/skills/<name>/`` in the sandbox (executables stay executable), and the
skill's instructions open with a note naming that folder and the files, so paths the instructions
give relative to their folder resolve there.

The note is part of the skill's text wherever that text is computed (loading it, and checking
at each turn whether it changed), so a skill whose files did not change is not reported as
edited; it carries a short fingerprint of the files, so a changed file is. The note names at
most ``MAX_LISTED_FILES`` files: it is re-sent on every step.
"""

from __future__ import annotations

import hashlib
import posixpath
import re
import shlex
import time
from collections.abc import Awaitable, Callable
from typing import Any

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from api.db.models import CustomSkillFileModel
from api.services.external_sources import external_source_store
from api.services.skills_lookup import _memory_skill_files
from specifications.interfaces.external_sources import LinkedFile
from specifications.interfaces.sandbox import SandboxDriverProtocol

SKILLS_ROOT = "/workspace/.majordome/skills"
MAX_LISTED_FILES = 30
CHMOD_TIMEOUT_SECONDS = 20
# The instructions of a skill are its root document: a file may not take its place.
ROOT_DOCUMENT = "SKILL.md"
# The bounds of a skill's files, and of one file (the one a source applies to a repository file).
MAX_FILE_BYTES = 1_000_000
MAX_FILES = 50
MAX_TOTAL_BYTES = 5_000_000
# The column holding a path (``custom_skill_files.path``).
MAX_PATH_CHARS = 1024


class SkillFileError(Exception):
    """What a skill cannot carry: its path, its text, or one of the bounds."""


# A skill's name is free text where it was written ("Code review: PR/MR"); its folder is one
# path segment of safe characters, so no name can point the folder (and the wipe that precedes a
# reload) outside ``SKILLS_ROOT``.
_UNSAFE_FOLDER_CHARS = re.compile(r"[^A-Za-z0-9_-]+")


def folder_name(name: str) -> str:
    """The one path segment a skill's files live under, for every runtime that writes them."""
    return _UNSAFE_FOLDER_CHARS.sub("-", name).strip("-") or "skill"


def folder_of(name: str) -> str:
    return f"{SKILLS_ROOT}/{folder_name(name)}"


# -- validation ------------------------------------------------------------------------------


def validate_files(files: list[LinkedFile]) -> list[LinkedFile]:
    """Refuse what a skill cannot carry, and return the files with normalised paths.

    A path is relative to the skill's folder, holds no control character, is not the root
    document and appears once. Content is UTF-8 text. The bounds apply to one file and to the
    whole set.
    """
    if len(files) > MAX_FILES:
        raise SkillFileError(
            f"A skill carries at most {MAX_FILES} files; this one has {len(files)}."
        )
    kept: list[LinkedFile] = []
    seen: set[str] = set()
    total = 0
    for file in files:
        path = file.path.strip()
        if not path:
            raise SkillFileError("A supporting file needs a path.")
        if len(path) > MAX_PATH_CHARS:
            raise SkillFileError(f"A path holds at most {MAX_PATH_CHARS} characters.")
        if any(ord(char) < 32 or ord(char) == 127 for char in path):
            raise SkillFileError(f"The path {path!r} holds control characters.")
        relative = posixpath.normpath(path)
        if posixpath.isabs(path) or relative.startswith("..") or relative == ".":
            raise SkillFileError(
                f"The path {path} leaves the skill's folder: give a path relative to it, "
                "such as scripts/run.sh."
            )
        if relative == ROOT_DOCUMENT:
            raise SkillFileError(
                "SKILL.md holds the skill's instructions: write them in the form instead."
            )
        if relative in seen:
            raise SkillFileError(f"A skill carries one file per path, and {relative} is twice.")
        seen.add(relative)
        size = _text_bytes(relative, file.content)
        if size > MAX_FILE_BYTES:
            raise SkillFileError(
                f"{relative} holds {size:,} bytes; a file carries at most "
                f"{MAX_FILE_BYTES:,} bytes of text."
            )
        total += size
        kept.append(LinkedFile(relative, file.content, file.executable))
    if total > MAX_TOTAL_BYTES:
        raise SkillFileError(
            f"The files of a skill carry at most {MAX_TOTAL_BYTES:,} bytes of text; these hold "
            f"{total:,}."
        )
    return kept


def _text_bytes(path: str, content: str) -> int:
    """The size of the file, refused when the content is not text."""
    try:
        payload = content.encode("utf-8")
    except UnicodeEncodeError as err:
        raise SkillFileError(f"{path} is not text: only UTF-8 text files are accepted.") from err
    if b"\x00" in payload:
        raise SkillFileError(f"{path} is not text: only UTF-8 text files are accepted.")
    return len(payload)


# -- storage ---------------------------------------------------------------------------------


async def files_of_skill(db_mgr: Any, org_id: str, skill_id: str) -> list[LinkedFile]:
    """The files attached to a skill where it was written (a skill of a source has none)."""
    if db_mgr is None:
        return list(_memory_skill_files.get(org_id, {}).get(skill_id, ()))
    statement = (
        select(CustomSkillFileModel)
        .where(CustomSkillFileModel.org_id == org_id, CustomSkillFileModel.skill_id == skill_id)
        .order_by(CustomSkillFileModel.path)
    )
    async with db_mgr.session(tenant_org_id=org_id) as session:
        rows = (await session.execute(statement)).scalars().all()
    return [LinkedFile(row.path, row.content or "", bool(row.executable)) for row in rows]


async def files_of_skills(
    db_mgr: Any, org_id: str, skill_ids: list[str]
) -> dict[str, list[LinkedFile]]:
    """The files each of these skills was given here, by skill id (one query for the list)."""
    wanted = [skill_id for skill_id in skill_ids if skill_id]
    if not wanted:
        return {}
    if db_mgr is None:
        bucket = _memory_skill_files.get(org_id, {})
        return {skill_id: list(bucket[skill_id]) for skill_id in wanted if bucket.get(skill_id)}
    statement = (
        select(CustomSkillFileModel)
        .where(CustomSkillFileModel.org_id == org_id, CustomSkillFileModel.skill_id.in_(wanted))
        .order_by(CustomSkillFileModel.path)
    )
    async with db_mgr.session(tenant_org_id=org_id) as session:
        rows = (await session.execute(statement)).scalars().all()
    found: dict[str, list[LinkedFile]] = {}
    for row in rows:
        found.setdefault(row.skill_id, []).append(
            LinkedFile(row.path, row.content or "", bool(row.executable))
        )
    return found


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


async def save_files(db_mgr: Any, org_id: str, skill_id: str, files: list[LinkedFile]) -> None:
    """Replace the files of a skill with ``files`` (validate them first): the set a save sends
    is the set the skill carries."""
    if db_mgr is None:
        _memory_skill_files.setdefault(org_id, {})[skill_id] = list(files)
        return
    async with db_mgr.session(tenant_org_id=org_id) as session:
        await replace_files(session, org_id, skill_id, files)


async def delete_files_of(db_mgr: Any, org_id: str, skill_id: str) -> None:
    """The skill is gone, so are its files."""
    if db_mgr is None:
        _memory_skill_files.get(org_id, {}).pop(skill_id, None)
        return
    async with db_mgr.session(tenant_org_id=org_id) as session:
        await session.execute(
            delete(CustomSkillFileModel).where(
                CustomSkillFileModel.org_id == org_id, CustomSkillFileModel.skill_id == skill_id
            )
        )


async def files_of(db_mgr: Any, org_id: str, skill_id: str) -> list[LinkedFile]:
    """The files a skill carries: its source's folder when it follows one, else its own."""
    links = await external_source_store(db_mgr).links_of_objects(org_id, "skill", [skill_id])
    link = links.get(skill_id)
    if link is not None:
        return list(link.files)
    return await files_of_skill(db_mgr, org_id, skill_id)


async def file_paths_of(db_mgr: Any, org_id: str, skill_ids: list[str]) -> dict[str, list[str]]:
    """The path of each file these skills carry, by skill id, read in one query."""
    links = await external_source_store(db_mgr).links_of_objects(org_id, "skill", skill_ids)
    found = {skill_id: [file.path for file in link.files] for skill_id, link in links.items()}
    stored = await files_of_skills(
        db_mgr, org_id, [skill_id for skill_id in skill_ids if skill_id not in links]
    )
    for skill_id, files in stored.items():
        found[skill_id] = [file.path for file in files]
    return found


# -- the skill's text ------------------------------------------------------------------------


def fingerprint_of(files: list[LinkedFile]) -> str:
    """8 hex characters over the paths, the executable flags and the contents: a change to any
    of them changes the text a loaded skill puts in effect."""
    digest = hashlib.sha256()
    for file in sorted(files, key=lambda f: f.path):
        digest.update(f"{file.path}\0{int(file.executable)}\0{file.content}\0".encode())
    return digest.hexdigest()[:8]


def files_note(name: str, files: list[LinkedFile]) -> str:
    """The line put before the skill's instructions; empty without files. It comes first so a
    long skill whose block is cut still tells the agent where its files are."""
    if not files:
        return ""
    listed = [f"{f.path} (executable)" if f.executable else f.path for f in files]
    shown = ", ".join(listed[:MAX_LISTED_FILES])
    more = len(listed) - MAX_LISTED_FILES
    if more > 0:
        shown += f", and {more} more (list the folder to see them)"
    return (
        f"[This skill's files are in `{folder_of(name)}/` in the sandbox; paths in these "
        f"instructions are relative to that folder: {shown} (files {fingerprint_of(files)}).]"
    )


def with_files(name: str, body: str, files: list[LinkedFile]) -> str:
    note = files_note(name, files)
    return f"{note}\n\n{body.strip()}" if note else body.strip()


# -- the sandbox -------------------------------------------------------------------------


def _safe_path(name: str, file: LinkedFile) -> str | None:
    """The file's place in the sandbox, or None when its path would leave the skill's folder."""
    relative = posixpath.normpath(file.path)
    if relative.startswith("..") or posixpath.isabs(relative) or relative == ".":
        return None
    return f"{folder_of(name)}/{relative}"


async def put_in_sandbox(
    driver: SandboxDriverProtocol, session_id: str, name: str, files: list[LinkedFile]
) -> None:
    """Write the skill's files into the sandbox, executables made executable. The folder is
    wiped first: the platform owns it, so a file the skill no longer carries cannot linger."""
    if not files:
        return
    await driver.exec_command(
        session_id,
        f"rm -rf {shlex.quote(folder_of(name))}",
        timeout_seconds=CHMOD_TIMEOUT_SECONDS,
    )
    executables: list[str] = []
    for file in files:
        path = _safe_path(name, file)
        if path is None:
            continue
        await driver.write_file(session_id, path, file.content)
        if file.executable:
            executables.append(path)
    if executables:
        await driver.exec_command(
            session_id,
            "chmod +x " + " ".join(shlex.quote(p) for p in executables),
            timeout_seconds=CHMOD_TIMEOUT_SECONDS,
        )


async def load_with_files(
    db_mgr: Any,
    org_id: str,
    skill_id: str,
    name: str,
    body: str,
    *,
    driver: SandboxDriverProtocol | None,
    session_id: str,
    prepare: Callable[[str], Awaitable[None]],
) -> str:
    """What loading an instruction skill gives the agent: its instructions and the note on its
    files, once they are in the sandbox (``prepare`` starts it). Without a sandbox the note is
    the same, so the text is the same as the one checked at the next turn."""
    files = await files_of(db_mgr, org_id, skill_id)
    if files and driver is not None:
        await prepare(session_id)
        await put_in_sandbox(driver, session_id, name, files)
    return with_files(name, body, files)
