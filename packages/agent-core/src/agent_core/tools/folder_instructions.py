"""A subfolder's ``AGENTS.md``, read the first time a turn reads or edits a file there."""

from __future__ import annotations

import posixpath
from collections.abc import Sequence
from typing import TYPE_CHECKING

from agent_core.context import ExecutionContext, current_execution_ctx
from agent_core.tools.project_instructions import (
    INSTRUCTION_FILENAMES,
    announce_cut,
    instruction_paths,
    read_instructions,
)
from specifications.interfaces.sandbox import SandboxDriverProtocol

if TYPE_CHECKING:
    from agent_core.tools.registry import ToolRegistry

WORKSPACE = "/workspace"
# One folder's file, and what a turn loads this way in all: the rest is for the agent to read.
FOLDER_INSTRUCTION_BYTES = 8_000
FOLDER_INSTRUCTIONS_PER_TURN = 32_000
MAX_FOLDER_DEPTH = 12
# Other people's code: a package's own instructions are not the repository's.
_THIRD_PARTY = frozenset({"node_modules", "vendor", "venv", "site-packages", "third_party"})
_MORE_ELSEWHERE = (
    "Other folders you work in may have their own AGENTS.md or CLAUDE.md: read it before you "
    "change files there."
)


def _folders(path: str, active_repository: str) -> list[str]:
    """The folders whose instructions apply to the file ``path``, outermost first.

    Below the active repository (a subagent's is its own tree) they are its subfolders, whose
    root file the prompt already carries; elsewhere in the workspace, another repository's root
    applies too.
    """
    base = active_repository.rstrip("/")
    inside = bool(base) and base != WORKSPACE and path.startswith(f"{base}/")
    if not inside:
        base = WORKSPACE
    if not path.startswith(f"{base}/"):
        return []
    parts: list[str] = []
    for part in path.removeprefix(f"{base}/").split("/")[:-1][:MAX_FOLDER_DEPTH]:
        if part.startswith(".") or part in _THIRD_PARTY:
            break
        parts.append(part)
    return [posixpath.join(base, *parts[: n + 1]) for n in range(len(parts))]


async def _section(
    ctx: ExecutionContext, driver: SandboxDriverProtocol, session_id: str, folder: str
) -> str:
    text = await read_instructions(
        driver,
        session_id,
        instruction_paths(folder),
        FOLDER_INSTRUCTION_BYTES,
        on_cut=announce_cut,
        base=ctx.policy.review_base,
    )
    if not text or ctx.instruction_chars > FOLDER_INSTRUCTIONS_PER_TURN:
        return ""
    ctx.instruction_chars += len(text)
    if ctx.instruction_chars > FOLDER_INSTRUCTIONS_PER_TURN:
        return _MORE_ELSEWHERE
    return f"These apply to the files under `{folder}`.{text}"


async def load_folder_instructions(
    registry: ToolRegistry, session_id: str, files: Sequence[str]
) -> str:
    """Bring in the instructions of the folders ``files`` are in that the turn has not seen.

    Each is its own part of a context note; a subagent has none, so it gets them as the text to add
    to its tool result (else ``""``)."""
    ctx, driver = current_execution_ctx.get(), registry._driver
    if ctx is None or driver is None:
        return ""
    sections: list[str] = []
    for path in files:
        if posixpath.basename(path) in INSTRUCTION_FILENAMES:
            ctx.instruction_folders.add(posixpath.dirname(path))
        for folder in _folders(path, ctx.active_repository):
            if folder in ctx.instruction_folders:
                continue
            ctx.instruction_folders.add(folder)
            section = await _section(ctx, driver, session_id, folder)
            # The notice is its own part: under the folder's, it would replace rules an earlier
            # turn was given whole.
            part = "*" if section == _MORE_ELSEWHERE else folder
            if section and not registry.add_standing_note(section, part):
                sections.append(section)
    return "\n\n" + "\n".join(sections) if sections else ""
