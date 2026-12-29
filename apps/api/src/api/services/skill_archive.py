"""Read an uploaded skill, as other agent tools package one, into a draft the editor shows.

A skill is a folder holding a ``SKILL.md`` (front matter, then instructions) and the files it
uses (``scripts/``, ``references/``, ``assets/``): the layout Claude Code, Claude and Codex share.
It arrives here as that ``SKILL.md`` alone or as the folder zipped (``.zip``, or ``.skill``, which
is a zip). Nothing is saved: the draft fills the editor, the person reviews it and saves it like
a skill written by hand, through the same validation.

The archive is untrusted: its size, its number of entries and every entry's real (not declared)
size are bounded before anything is decompressed past them, and an entry whose path leaves the
skill's folder is never taken.
"""

from __future__ import annotations

import io
import posixpath
import stat
import zipfile
from dataclasses import dataclass, field

from api.services.skill_files import (
    MAX_FILE_BYTES,
    MAX_FILES,
    MAX_TOTAL_BYTES,
    ROOT_DOCUMENT,
    SkillFileError,
    validate_files,
)
from api.services.skill_import import (
    MAX_SKILL_DOCUMENT_BYTES,
    SkillImportError,
    parse_skill_markdown,
)
from specifications.interfaces.external_sources import LinkedFile

# What an upload may weigh, compressed; what its entries may hold, decompressed. The second
# bound is the skill's own (its document and its files) with room for the entries it skips.
MAX_UPLOAD_BYTES = 10_000_000
MAX_EXPANDED_BYTES = 2 * (MAX_TOTAL_BYTES + MAX_SKILL_DOCUMENT_BYTES)
MAX_ENTRIES = 1_000
_ZIP_MAGIC = b"PK\x03\x04"
# Folders and files archivers add that belong to no skill.
_JUNK_PARTS = frozenset({"__MACOSX", ".DS_Store", ".git"})


@dataclass(frozen=True)
class SkippedFile:
    """An entry of the archive the skill does not carry, and why."""

    path: str
    reason: str


@dataclass(frozen=True)
class SkillDraft:
    name: str
    description: str
    body: str
    files: list[LinkedFile] = field(default_factory=list)
    skipped: list[SkippedFile] = field(default_factory=list)


def parse_skill_upload(filename: str, data: bytes) -> SkillDraft:
    """The draft an uploaded ``SKILL.md`` or zipped skill folder describes.

    Raises ``SkillImportError`` with the reason when it is neither, or carries more than a skill
    may (the bounds of ``skill_files``).
    """
    if len(data) > MAX_UPLOAD_BYTES:
        raise SkillImportError(
            f"The upload holds {len(data):,} bytes; a skill is at most {MAX_UPLOAD_BYTES:,}."
        )
    if data.startswith(_ZIP_MAGIC):
        return _from_archive(data)
    if filename.lower().endswith((".zip", ".skill")):
        raise SkillImportError(f"{filename} is not a zip archive.")
    return _from_markdown(data)


def _from_markdown(data: bytes) -> SkillDraft:
    try:
        document = data.decode("utf-8")
    except UnicodeDecodeError as err:
        raise SkillImportError("SKILL.md is not UTF-8 text.") from err
    imported = parse_skill_markdown(document)
    return SkillDraft(imported.name, imported.description, imported.body)


def _from_archive(data: bytes) -> SkillDraft:
    try:
        archive = zipfile.ZipFile(io.BytesIO(data))
    except Exception as err:  # also a newer zip version, or a file name that cannot be decoded
        raise SkillImportError("The archive cannot be read as a zip file.") from err
    with archive:
        entries = [info for info in archive.infolist() if not info.is_dir()]
        if len(entries) > MAX_ENTRIES:
            raise SkillImportError(
                f"The archive holds {len(entries):,} files; a skill's is at most {MAX_ENTRIES:,}."
            )
        root, document = _root_document(entries)
        budget = _Budget(MAX_EXPANDED_BYTES)
        imported = parse_skill_markdown(_text(archive, document, budget) or "")
        files, skipped = _carried_files(archive, entries, root, document, budget)
    try:
        files = validate_files(files)
    except SkillFileError as err:
        raise SkillImportError(str(err)) from err
    return SkillDraft(imported.name, imported.description, imported.body, files, skipped)


def _root_document(entries: list[zipfile.ZipInfo]) -> tuple[str, zipfile.ZipInfo]:
    """The skill's folder in the archive and its ``SKILL.md``: the archive holds exactly one."""
    documents = [
        info
        for info in entries
        if posixpath.basename(info.filename) == ROOT_DOCUMENT and not _is_junk(info.filename)
    ]
    if not documents:
        raise SkillImportError(f"The archive holds no {ROOT_DOCUMENT}: a skill's folder needs one.")
    # A skill's own folders may hold a document named like it (an example, a template): the
    # outermost one is the skill's.
    shallowest = min(info.filename.count("/") for info in documents)
    outermost = [info for info in documents if info.filename.count("/") == shallowest]
    if len(outermost) > 1:
        folders = ", ".join(sorted(posixpath.dirname(i.filename) or "." for i in outermost))
        raise SkillImportError(
            f"The archive holds several skills ({folders}): upload one at a time, or connect "
            "the repository they come from as a source."
        )
    document = outermost[0]
    return posixpath.dirname(document.filename), document


def _carried_files(
    archive: zipfile.ZipFile,
    entries: list[zipfile.ZipInfo],
    root: str,
    document: zipfile.ZipInfo,
    budget: _Budget,
) -> tuple[list[LinkedFile], list[SkippedFile]]:
    files: list[LinkedFile] = []
    skipped: list[SkippedFile] = []
    for info in entries:
        if info is document or _is_junk(info.filename):
            continue
        relative = _relative(info.filename, root)
        if relative is None:
            skipped.append(SkippedFile(info.filename, "outside the skill's folder"))
            continue
        if info.file_size > MAX_FILE_BYTES:
            skipped.append(SkippedFile(relative, f"larger than {MAX_FILE_BYTES:,} bytes"))
            continue
        content = _text(archive, info, budget)
        if content is None:
            skipped.append(SkippedFile(relative, "not UTF-8 text"))
            continue
        files.append(LinkedFile(relative, content, _executable(info)))
    # The order a stored skill lists its files in, whatever order the archiver wrote them.
    files.sort(key=lambda file: file.path)
    if len(files) > MAX_FILES:
        raise SkillImportError(
            f"The skill carries {len(files)} text files; a skill carries at most {MAX_FILES}."
        )
    return files, skipped


def _relative(name: str, root: str) -> str | None:
    """``name`` relative to the skill's folder, or None when it is not inside it."""
    if root and not name.startswith(f"{root}/"):
        return None
    relative = posixpath.normpath(name[len(root) + 1 :] if root else name)
    if posixpath.isabs(relative) or relative == "." or relative.split("/")[0] == "..":
        return None
    return relative


class _Budget:
    """The decompressed bytes the whole archive may still yield. ``zipfile`` stops an entry at
    its declared size and fails it on a mismatch; this bounds the sum of those sizes."""

    def __init__(self, remaining: int) -> None:
        self.remaining = remaining

    def take(self, archive: zipfile.ZipFile, info: zipfile.ZipInfo, limit: int) -> bytes:
        cap = min(limit, self.remaining)
        try:
            with archive.open(info) as stream:
                payload = stream.read(cap + 1)
        # Besides a damaged entry: RuntimeError for a password, NotImplementedError for a
        # compression method, and whatever another decompressor raises.
        except Exception as err:
            raise SkillImportError(f"{info.filename} cannot be read: {err}") from err
        if len(payload) > cap:
            raise SkillImportError(
                f"{info.filename} expands past what a skill may hold: the archive is refused."
            )
        self.remaining -= len(payload)
        return payload


def _text(archive: zipfile.ZipFile, info: zipfile.ZipInfo, budget: _Budget) -> str | None:
    """The entry's text, or None when it is not UTF-8 text."""
    limit = (
        MAX_SKILL_DOCUMENT_BYTES
        if posixpath.basename(info.filename) == ROOT_DOCUMENT
        else MAX_FILE_BYTES
    )
    payload = budget.take(archive, info, limit)
    if b"\x00" in payload:
        return None
    try:
        return payload.decode("utf-8")
    except UnicodeDecodeError:
        return None


def _executable(info: zipfile.ZipInfo) -> bool:
    """Whether a Unix archiver stored the entry with an execute bit."""
    mode = info.external_attr >> 16
    return bool(mode & (stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH))


def _is_junk(name: str) -> bool:
    return any(part in _JUNK_PARTS for part in name.split("/"))
