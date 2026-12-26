"""Workspace seeding for session forks and isolated subagents.

The child gets a workspace of its own, copied volume to volume by the driver: everything
travels (binary files, permissions, links, ``.git``) and the parent is never written to.
"""

from __future__ import annotations

from dataclasses import dataclass

from specifications.interfaces.sandbox import SandboxDriverProtocol, WorkspaceSpec

# Origin markers recorded in ``metadata.workspace_origin`` so the API (and the driver
# policy) can tell how the child workspace was produced.
ORIGIN_GIT = "git"
ORIGIN_FILES = "files"
ORIGIN_EMPTY = "empty"


@dataclass(frozen=True)
class SeedResult:
    """How a child workspace was seeded, and how many files it received."""

    origin: str
    file_count: int


async def seed_workspace_from(
    driver: SandboxDriverProtocol, parent_session_id: str, child_spec: WorkspaceSpec
) -> SeedResult:
    """Create the child workspace as a copy of the parent's, or raise.

    Returns the origin marker for ``metadata.workspace_origin``: ``git`` when the parent
    is a repository, ``files`` for a plain directory, ``empty`` when it had no files.
    """
    copied = await driver.copy_workspace(parent_session_id, child_spec)
    if copied.is_repository:
        return SeedResult(origin=ORIGIN_GIT, file_count=copied.files)
    if copied.files:
        return SeedResult(origin=ORIGIN_FILES, file_count=copied.files)
    return SeedResult(origin=ORIGIN_EMPTY, file_count=0)
