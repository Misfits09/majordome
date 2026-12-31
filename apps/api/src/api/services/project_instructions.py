"""Repository-level agent instructions (``AGENTS.md`` / ``CLAUDE.md``) for a session's prompt."""

from __future__ import annotations

from collections.abc import Callable

from agent_core.tools.project_instructions import instruction_paths, read_root_instructions

from specifications.interfaces.agent import REPOSITORY_INSTRUCTION_BYTES, ReviewBase
from specifications.interfaces.sandbox import SandboxDriverProtocol

WORKSPACE_ROOT = "/workspace"


def candidate_paths(active_repository: str | None) -> list[str]:
    """Where the instructions live: the session's active repository, else the workspace."""
    roots = [active_repository] if active_repository else []
    roots.append(WORKSPACE_ROOT)
    return [path for root in roots for path in instruction_paths(root)]


async def load_project_instructions(
    driver: SandboxDriverProtocol,
    session_id: str,
    active_repository: str | None,
    max_bytes: int = REPOSITORY_INSTRUCTION_BYTES,
    on_cut: Callable[[str, int, int], None] | None = None,
    base: ReviewBase | None = None,
) -> str | None:
    """Return the prompt section for the first instructions file found, or ``None``."""
    # The workspace's own is written there by whoever runs commands: no reviewer follows it.
    paths = candidate_paths(active_repository)
    if base is not None:
        paths = instruction_paths(active_repository) if active_repository else []
    return await read_root_instructions(
        driver, session_id, active_repository or WORKSPACE_ROOT, paths, max_bytes, on_cut, base
    )
