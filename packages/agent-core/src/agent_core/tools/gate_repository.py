"""Which repository a gated call acts in: what the person reads before approving, and what an
approval remembered per repository covers."""

from __future__ import annotations

import logging
import shlex
from collections.abc import Callable, Mapping
from typing import Any

from agent_core.permissions import ACTION_CLASSIFIED_TOOLS
from agent_core.tools import github_generic
from agent_core.tools.repository import (
    InvalidRepositoryError,
    parse_any_repository,
    parse_repository,
)
from specifications.interfaces.git_host import ForgeApiProtocol
from specifications.interfaces.sandbox import SandboxDriverProtocol

logger = logging.getLogger(__name__)


def named_repository(
    name: str,
    arguments: Mapping[str, Any],
    forge_of: Callable[[str], ForgeApiProtocol | None],
) -> str | None:
    """The repository a call itself names, ``""`` when it acts in none or in several, ``None``
    when it acts where its folder is."""
    if name == "github_api":
        return github_generic.call_repository(dict(arguments))
    if name == "repo_foreach":
        return ""
    if name != "git_open_pr" and name not in ACTION_CLASSIFIED_TOOLS:
        return None
    key = "target_repository" if name == "git_open_pr" else "repository"
    if not (raw := str(arguments.get(key) or "").strip()):
        return None
    try:
        found = parse_any_repository(raw, forge_of)
    except InvalidRepositoryError:
        return ""  # the tool refuses it too
    return found.slug.lower() if found.forge == "github" else found.url.removesuffix(".git")


async def repository_of_folder(driver: SandboxDriverProtocol, session_id: str, folder: str) -> str:
    """``owner/name`` of the clone holding ``folder`` (from its ``origin``), or ``""``.

    The remote URL may carry a credential, so only the parsed slug ever leaves this function.
    """
    try:
        result = await driver.exec_command(
            session_id,
            f"git -C {shlex.quote(folder)} remote get-url origin",
            timeout_seconds=15,
        )
    except Exception as err:
        logger.debug("No repository for %s in %s: %s", folder, session_id, err)
        return ""
    url = (result.stdout or "").strip().splitlines()
    if result.exit_code != 0 or not url:
        return ""
    raw = url[0].strip()
    try:
        return parse_repository(raw).slug.lower()
    except InvalidRepositoryError:
        # An ``https://user:token@github.com/...`` remote is refused by the strict parser; the
        # slug is still the path's last two segments.
        path = raw.split("github.com", 1)[-1].strip(":/").removesuffix(".git")
        parts = [p for p in path.split("/") if p]
        return "/".join(parts[-2:]).lower() if len(parts) >= 2 and "github.com" in raw else ""
