"""The agent's own plan and progress files, as they stand in the workspace.

In a review they are taken only when the reviewer wrote them: a pull request can commit a
``.majordome/PLAN.md`` of its own, which would come back to the reviewer as its own plan.
"""

from __future__ import annotations

import shlex
from typing import Any

from specifications.interfaces.agent import ReviewBase

PLAN_FILE, PROGRESS_FILE = "PLAN.md", "PROGRESS.md"
_CHECK_TIMEOUT_SECONDS = 30


async def read_plan_file(
    driver: Any, session_id: str, name: str, active_repo: str = "", base: ReviewBase | None = None
) -> str:
    """``name`` in the active repository, else in the workspace; empty when there is none, or
    when the turn reviews (``base``) and the file is the change's."""
    slug = active_repo.rstrip("/").split("/")[-1] if active_repo else ""
    for folder in [slug, ""] if slug else [""]:
        path = f"{folder}/.majordome/{name}".lstrip("/")
        try:
            text = await driver.read_file(session_id, path)
            if not isinstance(text, str) or not text.strip():
                continue
            if base is None or await _is_the_reviewers(driver, session_id, name, folder, slug):
                return text
        except Exception:
            continue  # not there
    return ""


async def _is_the_reviewers(
    driver: Any, session_id: str, name: str, folder: str, slug: str
) -> bool:
    """Whether no checkout tracks the file: neither it, nor through a link to another one."""
    file = f".majordome/{name}"
    listed = f"git ls-files --error-unmatch -- {file} >/dev/null 2>&1"
    if folder:
        # 1: git knows the checkout and not the file; anything else is not an answer.
        own = f"{{ {listed}; [ $? = 1 ]; }}"
    else:
        # Usually in no checkout. Up to 0.20.0 the change's own file was copied here.
        own = f"! {listed}"
        if slug:
            own += f" && ! cmp -s {file} {shlex.quote(f'./{slug}/{file}')}"
    command = (
        f"cd {shlex.quote(f'/workspace/{folder}')} && "
        f'[ "$(realpath {file})" = "$(pwd -P)/{file}" ] && {own}'
    )
    checked = await driver.exec_command(session_id, command, timeout_seconds=_CHECK_TIMEOUT_SECONDS)
    return bool(checked.exit_code == 0)
