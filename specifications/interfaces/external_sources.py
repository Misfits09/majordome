"""External sources: repositories the platform takes objects from, the repository staying their
source of truth.

A source names a repository and a ref (a branch, kept up to date, or a full commit SHA, pinned:
``is_commit``), an owner (see ``ownership.py``) and how the platform
reads it: ``app`` (the organization's GitHub App installation) or ``member`` (the linked GitHub
account of the member who owns a personal source; its objects only go to that member's personal
ones). Reading the repository gives a ``Catalogue``, what the repository offers; a person then
imports the entries they choose, and each imported object keeps a ``SourceLink``.

Synchronisation follows the repository: an entry that changed is updated, one whose folder moved
is followed when only one new folder can be it, and one that disappeared is deactivated and
flagged ``missing``. What could not be read for a passing reason is left as it was and read again;
only content the platform does not accept (``SourceContentError``) marks an entry ``invalid``. An object linked to a source is never edited on the
platform; a change to it becomes a pull request on the repository, opened with the linked
GitHub account of the member who asks for it.

Skills are the only kind of entry today. The source, the reader, the catalogue and the link
know nothing specific to skills: another kind (agents, knowledge bases) adds a value to
``ENTRY_KINDS``, a way to find its entries in a tree, and the importer of its objects.
"""

from __future__ import annotations

import re
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Literal, Protocol

from specifications.interfaces.git_host import ChangeRequest

SourceAuth = Literal["app", "member"]
SOURCE_AUTHS: tuple[SourceAuth, ...] = ("app", "member")
# ``pending``: never read yet; ``ok``: the last read succeeded; ``error``: it failed (``last_error``).
SOURCE_STATUSES = ("pending", "ok", "error")
ENTRY_KINDS = ("skill",)
# ``synced``: the object matches the repository; ``missing``: the entry left the repository (the
# object is deactivated); ``invalid``: the entry is there but cannot be read (the object keeps its
# last good content); ``restored``: a person put an earlier version back, which stays until the
# entry's folder changes again.
LINK_STATUSES = ("synced", "missing", "invalid", "restored")
_COMMIT = re.compile(r"[0-9a-fA-F]{40}|[0-9a-fA-F]{64}")


def is_commit(ref: str) -> bool:
    """Whether ``ref`` is a full commit SHA: the source is pinned to it. Anything else names a
    branch, which is followed."""
    return _COMMIT.fullmatch(ref) is not None


@dataclass(frozen=True)
class SourceFile:
    """A file of a repository at one commit, as its tree lists it."""

    path: str
    # The forge's content id of the file (git's blob id): equal ids mean equal contents.
    blob_id: str
    size: int = 0
    executable: bool = False
    # A symbolic link: its blob holds the target's path, not a file's text.
    symlink: bool = False


@dataclass(frozen=True)
class RepositoryIdentity:
    """A repository as its forge knows it now, whatever it was called when connected."""

    # The forge's permanent id: it survives a rename, and a new repository under the old name
    # has another one.
    id: str
    full_name: str
    default_branch: str = "main"


@dataclass(frozen=True)
class CatalogueEntry:
    """Something the repository offers: a folder holding one object of ``kind``."""

    kind: str
    # The folder of the entry in the repository (``teams/data/bq-envs``); its identity.
    path: str
    name: str
    description: str = ""
    # The plugins of the repository's manifest that list the entry (none without a manifest).
    plugins: tuple[str, ...] = ()
    # The entry's other files, relative to ``path`` (scripts, references).
    files: tuple[str, ...] = ()
    # The content id of the entry's main document (a skill's ``SKILL.md``).
    document_id: str = ""
    # Changes whenever the main document or any of the files change.
    digest: str = ""
    # Why the entry cannot be imported (an invalid ``SKILL.md``); empty when it can.
    problem: str = ""
    # The main document could not be read for a passing reason (``problem`` says which): the
    # entry is read again at the next synchronisation, and nothing is concluded from it.
    unread: bool = False


@dataclass(frozen=True)
class CataloguePlugin:
    """A collection the repository's manifest (``.claude-plugin/marketplace.json``) declares."""

    name: str
    description: str = ""
    # The ``path`` of each entry the plugin holds.
    entries: tuple[str, ...] = ()


@dataclass(frozen=True)
class Catalogue:
    """What a repository offers at one commit."""

    commit: str
    has_manifest: bool = False
    plugins: tuple[CataloguePlugin, ...] = ()
    entries: tuple[CatalogueEntry, ...] = ()
    # What was left out and why (a plugin hosted in another repository, an unreadable manifest).
    notes: tuple[str, ...] = ()

    def entry(self, path: str) -> CatalogueEntry | None:
        return next((e for e in self.entries if e.path == path), None)


@dataclass
class ExternalSource:
    """A repository connected to the organization, owned like any shared object."""

    id: str
    org_id: str
    name: str
    # ``owner/name`` on the forge.
    repository: str
    # The branch followed, or the commit the source is pinned to (``is_commit``).
    ref: str
    auth: SourceAuth = "app"
    scope: str = "org"
    user_id: str | None = None
    team_id: str | None = None
    status: str = "pending"
    last_commit: str = ""
    last_synced_at: int | None = None
    last_error: str = ""
    catalogue: Catalogue | None = None
    # When the periodic synchronisation reads it next (a push webhook brings it forward).
    next_sync_at: int = 0
    created_by: str = ""
    created_at: int = field(default_factory=lambda: int(time.time()))
    updated_at: int = field(default_factory=lambda: int(time.time()))
    # The forge's permanent id of the repository, learned at the first read.
    repository_id: str = ""


@dataclass(frozen=True)
class LinkedFile:
    """A file a skill carries next to its instructions, relative to the skill's folder.

    Two origins give one shape: the folder of an entry the skill was imported from (its
    ``scripts/``, ``references/``, ``assets/``), and the files a person attached where the skill
    was written. Both end up in the same place when the agent loads the skill
    (``services/skill_files.py``), so the writer, the note and the harness read one list.
    """

    path: str
    content: str
    executable: bool = False


@dataclass
class SourceLink:
    """Where an imported object comes from, and how it stands against the repository."""

    id: str
    org_id: str
    source_id: str
    kind: str
    # The imported object (a skill's id).
    object_id: str
    # The entry's folder in the repository.
    path: str
    plugin: str | None = None
    commit: str = ""
    document_id: str = ""
    digest: str = ""
    status: str = "synced"
    # Why the link is not ``synced``, or what the last synchronisation could not apply.
    problem: str = ""
    files: list[LinkedFile] = field(default_factory=list)
    created_at: int = field(default_factory=lambda: int(time.time()))
    updated_at: int = field(default_factory=lambda: int(time.time()))
    # The synchronisation switched the object off because its entry left: only then does the
    # entry's return switch it back on. A person's own choice is never undone.
    deactivated_by_sync: bool = False


class SourceReadError(RuntimeError):
    """The repository could not be read; the message says why, for the person. Unless it is a
    ``SourceContentError``, the reason may pass: nothing is concluded and it is read again."""


class SourceContentError(SourceReadError):
    """The content itself is not acceptable (not text, too large): reading it again would not
    change anything."""


class SourceReaderProtocol(Protocol):
    """Reads one repository on its forge with one credential, never through a sandbox."""

    repository: str

    async def identity(self) -> RepositoryIdentity:
        """What the forge calls this repository now, following a rename."""
        ...

    async def resolve(self, ref: str) -> str:
        """The commit ``ref`` (a branch) points to now; a commit SHA is itself."""
        ...

    async def list_files(self, commit: str) -> list[SourceFile]:
        """Every file of the repository at ``commit``."""
        ...

    async def read(self, file: SourceFile) -> bytes:
        """The contents of one file of a ``list_files`` result (``SourceContentError`` when it
        is too large to be read)."""
        ...

    def web_url(self, ref: str, path: str) -> str:
        """Where a person sees ``path`` at ``ref`` on the forge."""
        ...


class SourceWriterProtocol(Protocol):
    """Proposes a change to a repository as a person: a branch, a commit, a pull request."""

    async def propose_file_change(
        self,
        *,
        base: str,
        path: str,
        content: str,
        expected_blob_id: str,
        branch: str,
        title: str,
        body: str,
    ) -> ChangeRequest:
        """Replace ``path`` on a new ``branch`` from ``base`` and open a pull request into it.

        Raises ``SourceReadError`` when ``path`` no longer has ``expected_blob_id`` on ``base``
        (the repository changed since the platform read it) or the forge refuses."""
        ...


class ExternalSourceStoreProtocol(ABC):
    """Durable sources and links of an organization."""

    @abstractmethod
    async def save_source(self, source: ExternalSource) -> ExternalSource:
        """Create or replace a source."""

    @abstractmethod
    async def record_read(self, source: ExternalSource) -> None:
        """Store what reading a source found (status, commit, catalogue, error, the repository's
        id and its name after a rename) and nothing else: a push that moved ``next_sync_at``
        during the read must not be undone by it."""

    @abstractmethod
    async def get_source(self, org_id: str, source_id: str) -> ExternalSource | None:
        """One source, or None."""

    @abstractmethod
    async def list_sources(self, org_id: str) -> list[ExternalSource]:
        """Every source of the organization (callers filter by ownership)."""

    @abstractmethod
    async def delete_source(self, org_id: str, source_id: str) -> bool:
        """Delete a source and its links. The objects stay, no longer linked, with the files
        their link held: it is all one change."""

    @abstractmethod
    async def sources_following(
        self, org_id: str, repository: str, ref: str
    ) -> list[ExternalSource]:
        """The organization's sources on ``repository`` (any case) following branch ``ref``."""

    @abstractmethod
    async def schedule(self, org_id: str, source_id: str, next_sync_at: int) -> None:
        """Move a source's next synchronisation."""

    @abstractmethod
    async def claim_due(self, now: int, interval_seconds: int) -> list[ExternalSource]:
        """Sources of every organization due by ``now``, each claimed once across replicas by
        moving its next synchronisation ``interval_seconds`` later."""

    @abstractmethod
    async def save_link(self, link: SourceLink) -> SourceLink:
        """Create or replace a link (one per object)."""

    @abstractmethod
    async def links_of_source(self, org_id: str, source_id: str) -> list[SourceLink]:
        """Every object imported from a source."""

    @abstractmethod
    async def links_of_objects(
        self, org_id: str, kind: str, object_ids: list[str]
    ) -> dict[str, SourceLink]:
        """The links of these objects, by object id (an object without one is absent)."""

    @abstractmethod
    async def delete_link(self, org_id: str, kind: str, object_id: str) -> None:
        """Forget where an object comes from (it was deleted)."""
