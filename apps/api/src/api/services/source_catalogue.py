"""What a repository offers: its skills, grouped by the plugins its manifest declares.

A skill is a folder holding a ``SKILL.md`` (the Agent Skills format), anywhere in the
repository, its root included; its other files (scripts, references) travel with it. A folder
inside another skill's folder belongs to that skill; a skill at the root holds what no other
skill holds, hidden folders excepted. Without ``.claude-plugin/marketplace.json`` every skill is
offered on its own; with one, each plugin it declares groups the skills under its folders, and
the skills no plugin claims are still offered. No layout is assumed beyond that.

A source's skill is bounded like an uploaded one (``SourceLimits``). What cannot be read for a
passing reason is marked ``unread`` and read again; nothing is concluded from it.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import posixpath
from collections.abc import Collection, Iterable
from dataclasses import dataclass, replace
from typing import Any

from api.services.skill_files import MAX_FILE_BYTES, MAX_FILES, MAX_TOTAL_BYTES
from api.services.skill_import import SkillImportError, parse_skill_markdown
from specifications.interfaces.external_sources import (
    Catalogue,
    CatalogueEntry,
    CataloguePlugin,
    SourceContentError,
    SourceFile,
    SourceReaderProtocol,
    SourceReadError,
)

logger = logging.getLogger(__name__)

MANIFEST_PATH = ".claude-plugin/marketplace.json"
SKILL_DOCUMENT = "SKILL.md"
# The path of a skill at the repository's root.
ROOT_FOLDER = "."
# Plugins without a ``skills`` list keep their skills here (the Claude Code plugin layout).
DEFAULT_PLUGIN_SKILLS = ("skills",)
READ_CONCURRENCY = 8
MAX_SKILLS = 500
# The columns holding an entry's folder (``external_source_links.path``) and its plugin.
MAX_FOLDER_CHARS = 1024
MAX_PLUGIN_CHARS = 120
MAX_PLUGIN_DESCRIPTION_CHARS = 4000
MAX_NOTES = 20
MAX_NOTE_CHARS = 300


def storable(text: str) -> str:
    """``text`` as every store takes it: PostgreSQL refuses a NUL and a lone surrogate."""
    return text.encode("utf-8", "replace").decode("utf-8").replace("\x00", "")


def _bound(name: str, default: int) -> int:
    try:
        value = int(os.getenv(name) or default)
    except ValueError:
        logger.warning("%s is not a number; using %d", name, default)
        return default
    return value if value > 0 else default


@dataclass(frozen=True)
class SourceLimits:
    """What a followed repository may bring: per skill the bounds of an uploaded one, and a
    number of skills per source. A deployment may raise them."""

    files: int
    total_bytes: int
    skills: int

    @staticmethod
    def current() -> SourceLimits:
        return SourceLimits(
            files=_bound("MAJORDOME_SKILL_SOURCE_MAX_FILES", MAX_FILES),
            total_bytes=_bound("MAJORDOME_SKILL_SOURCE_MAX_BYTES", MAX_TOTAL_BYTES),
            skills=_bound("MAJORDOME_SKILL_SOURCE_MAX_SKILLS", MAX_SKILLS),
        )


@dataclass(frozen=True)
class SkillFolder:
    """A skill's folder at one commit: its ``SKILL.md`` and its other files."""

    path: str
    document: SourceFile
    files: tuple[SourceFile, ...]

    def relative(self, file: SourceFile) -> str:
        return posixpath.relpath(file.path, self.path)

    def over_limits(self, limits: SourceLimits) -> str:
        """Why the folder holds more than a skill may, or empty. A file too large to be read
        is left out rather than counted."""
        carried = [f for f in self.files if not f.symlink and f.size <= MAX_FILE_BYTES]
        if len(carried) > limits.files:
            return (
                f"Its folder holds {len(carried):,} files; a skill carries at most "
                f"{limits.files:,}."
            )
        total = sum(f.size for f in carried)
        if total > limits.total_bytes:
            return (
                f"Its files hold {total:,} bytes; a skill carries at most {limits.total_bytes:,}."
            )
        return ""


@dataclass(frozen=True)
class _PluginSpec:
    name: str
    description: str
    folders: tuple[str, ...]


def _owning_folder(path: str, folders: Collection[str]) -> str | None:
    """The outermost of ``folders`` holding ``path``: one walk up the path, whatever their
    number."""
    end = path.find("/")
    while end != -1:
        if path[:end] in folders:
            return path[:end]
        end = path.find("/", end + 1)
    return None


def skill_folders(files: Iterable[SourceFile]) -> dict[str, SkillFolder]:
    """Every skill folder of a tree, by path; a nested ``SKILL.md`` stays its parent's file."""
    every = list(files)
    documents = {
        posixpath.dirname(f.path) or ROOT_FOLDER: f
        for f in every
        if posixpath.basename(f.path) == SKILL_DOCUMENT
    }
    nested = set(documents) - {ROOT_FOLDER}
    outermost = sorted(f for f in nested if _owning_folder(f, nested) is None)
    contents: dict[str, list[SourceFile]] = {folder: [] for folder in outermost}
    if ROOT_FOLDER in documents:
        contents[ROOT_FOLDER] = []
    held = set(outermost)
    for file in every:
        owner = _owning_folder(file.path, held)
        if owner is None and ROOT_FOLDER in documents and not file.path.startswith("."):
            owner = ROOT_FOLDER
        if owner is not None and file.path != documents[owner].path:
            contents[owner].append(file)
    return {
        folder: SkillFolder(folder, documents[folder], tuple(sorted(found, key=lambda f: f.path)))
        for folder, found in contents.items()
    }


def digest_of(folder: SkillFolder) -> str:
    """Changes whenever ``SKILL.md`` or any other file of the folder changes (blob ids are
    content hashes), so an unchanged skill is recognised without reading it."""
    parts = [f"{SKILL_DOCUMENT}:{folder.document.blob_id}"]
    parts += [f"{folder.relative(f)}:{f.blob_id}:{int(f.executable)}" for f in folder.files]
    return hashlib.sha256("\n".join(parts).encode("utf-8", "replace")).hexdigest()


async def read_text(reader: SourceReaderProtocol, file: SourceFile) -> str:
    """A file's text; ``SourceContentError`` when it is not UTF-8 text."""
    raw = await reader.read(file)
    try:
        if b"\x00" in raw:
            raise SourceContentError(f"{file.path} is not UTF-8 text.")
        return raw.decode("utf-8")
    except UnicodeDecodeError as err:
        raise SourceContentError(f"{file.path} is not UTF-8 text.") from err


async def _parsed(
    reader: SourceReaderProtocol, folder: SkillFolder, entry: CatalogueEntry
) -> CatalogueEntry:
    """``entry`` with the name and description its ``SKILL.md`` gives, or why it gives none."""
    if folder.document.symlink:
        return replace(entry, problem="SKILL.md is a symbolic link.")
    try:
        parsed = parse_skill_markdown(await read_text(reader, folder.document))
    except (SkillImportError, SourceContentError) as err:
        return replace(entry, problem=storable(str(err)))
    except SourceReadError as err:
        return replace(entry, problem=storable(str(err)), unread=True)
    except Exception as err:  # one entry's surprise is that entry's problem, never the source's
        logger.exception("%s of %s could not be read", folder.document.path, reader.repository)
        return replace(
            entry, problem=f"SKILL.md could not be read ({type(err).__name__}).", unread=True
        )
    return replace(entry, name=parsed.name, description=parsed.description)


async def _describe(
    reader: SourceReaderProtocol,
    folder: SkillFolder,
    known: dict[str, CatalogueEntry],
    before: CatalogueEntry | None,
    limits: SourceLimits,
) -> CatalogueEntry:
    fallback = reader.repository if folder.path == ROOT_FOLDER else folder.path
    entry = CatalogueEntry(
        kind="skill",
        path=folder.path,
        name=storable(posixpath.basename(fallback)),
        files=tuple(storable(folder.relative(f)) for f in folder.files if not f.symlink),
        document_id=folder.document.blob_id,
        digest=digest_of(folder),
    )
    cached = known.get(folder.document.blob_id)
    if cached is not None:
        # Same SKILL.md as the last read: its name and description are the same.
        entry = replace(entry, name=cached.name, description=cached.description)
    else:
        entry = await _parsed(reader, folder, entry)
    if entry.unread and before is not None:
        return replace(entry, name=before.name, description=before.description)
    if len(folder.path) > MAX_FOLDER_CHARS:
        return replace(entry, problem="Its folder's path is too long.")
    over = folder.over_limits(limits)
    return replace(entry, problem=over) if over and not entry.problem else entry


def _local_folder(base: str, relative: str) -> str | None:
    joined = posixpath.normpath(posixpath.join(base, relative))
    if joined.startswith("..") or joined.startswith("/"):
        return None
    return "" if joined == "." else joined


def _plugin_spec(raw: Any) -> tuple[_PluginSpec | None, str]:
    if not isinstance(raw, dict) or not str(raw.get("name") or "").strip():
        return None, "A plugin of the manifest has no name; it was left out."
    name = storable(str(raw["name"]).strip())
    if len(name) > MAX_PLUGIN_CHARS:
        return None, (
            f"Plugin '{name[:40]}…' has a name over {MAX_PLUGIN_CHARS} characters; it was left out."
        )
    source = raw.get("source", ".")
    if not isinstance(source, str):
        return None, (
            f"Plugin '{name}' lives in another repository; connect that repository to offer it."
        )
    outside = f"Plugin '{name}' points outside the repository; it was left out."
    base = _local_folder(".", source)
    if base is None:
        return None, outside
    skills = raw.get("skills")
    if isinstance(skills, str):
        skills = [skills]
    listed = [str(s) for s in skills] if isinstance(skills, list) else list(DEFAULT_PLUGIN_SKILLS)
    folders = tuple(f for f in (_local_folder(base or ".", s) for s in listed) if f is not None)
    if not folders:
        return None, outside
    description = storable(str(raw.get("description") or ""))[:MAX_PLUGIN_DESCRIPTION_CHARS]
    return _PluginSpec(name, description, folders), ""


def parse_manifest(text: str) -> tuple[list[_PluginSpec], list[str]]:
    """The plugins a ``marketplace.json`` declares, and what was left out."""
    try:
        manifest = json.loads(text)
    except (ValueError, RecursionError) as err:
        return [], [f"{MANIFEST_PATH} is not valid JSON ({err}); skills are offered on their own."]
    raw_plugins = manifest.get("plugins") if isinstance(manifest, dict) else None
    if not isinstance(raw_plugins, list):
        return [], [f"{MANIFEST_PATH} lists no plugins; skills are offered on their own."]
    specs: list[_PluginSpec] = []
    notes: list[str] = []
    for raw in raw_plugins:
        spec, note = _plugin_spec(raw)
        if spec is not None:
            specs.append(spec)
        if note:
            notes.append(note)
    return specs, notes


def _within(path: str, folder: str) -> bool:
    return folder == "" or path == folder or path.startswith(folder + "/")


def group_by_plugin(
    entries: list[CatalogueEntry], specs: list[_PluginSpec]
) -> tuple[list[CatalogueEntry], list[CataloguePlugin]]:
    """Each entry with the plugins whose folders hold it, and each plugin with its entries."""
    plugins = [
        CataloguePlugin(
            name=spec.name,
            description=spec.description,
            entries=tuple(e.path for e in entries if any(_within(e.path, f) for f in spec.folders)),
        )
        for spec in specs
    ]
    grouped = [
        replace(e, plugins=tuple(p.name for p in plugins if e.path in p.entries)) for e in entries
    ]
    return grouped, plugins


def _offered(
    folders: dict[str, SkillFolder], limit: int, keep: Collection[str]
) -> tuple[list[SkillFolder], str]:
    """At most ``limit`` skills, those already imported (``keep``) first, and what was left
    out."""
    ordered = sorted(folders.values(), key=lambda f: (f.path not in keep, f.path))
    left = len(ordered) - limit
    if left <= 0:
        return ordered, ""
    return ordered[:limit], (
        f"A source offers at most {limit:,} skills; {left:,} of this repository's are left out."
    )


async def build_catalogue(
    reader: SourceReaderProtocol,
    commit: str,
    previous: Catalogue | None = None,
    keep: Collection[str] = (),
) -> tuple[Catalogue, dict[str, SkillFolder]]:
    """The catalogue of ``commit`` and its skill folders (for importing from it).

    A ``SKILL.md`` already read without a problem in ``previous`` (same blob id) is not read
    again."""
    files = await reader.list_files(commit)
    folders = skill_folders(files)
    before = {e.path: e for e in (previous.entries if previous else ())}
    known = {e.document_id: e for e in before.values() if e.document_id and not e.problem}
    limits = SourceLimits.current()
    offered, left_out = _offered(folders, limits.skills, keep)
    limit = asyncio.Semaphore(READ_CONCURRENCY)

    async def describe(folder: SkillFolder) -> CatalogueEntry:
        async with limit:
            return await _describe(reader, folder, known, before.get(folder.path), limits)

    entries = list(await asyncio.gather(*(describe(f) for f in offered)))
    manifest = next((f for f in files if f.path == MANIFEST_PATH), None)
    notes: list[str] = []
    plugins: list[CataloguePlugin] = []
    if manifest is not None:
        try:
            specs, notes = parse_manifest(await read_text(reader, manifest))
            entries, plugins = group_by_plugin(entries, specs)
        except SourceContentError as err:
            notes = [f"{err} Skills are offered on their own."]
    catalogue = Catalogue(
        commit=commit,
        has_manifest=manifest is not None,
        plugins=tuple(plugins),
        entries=tuple(sorted(entries, key=lambda e: e.path)),
        notes=tuple(
            storable(note)[:MAX_NOTE_CHARS]
            for note in [*([left_out] if left_out else []), *notes][:MAX_NOTES]
        ),
    )
    return catalogue, folders
