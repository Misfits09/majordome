"""What the person wrote, as the model reads it.

A pasted log can be larger than the model's window: kept whole it fails this turn, and every later
one. Past a share of the window it becomes a file of the session, and the conversation holds its
beginning, its end and its path. The history the person sees keeps their message as they sent it.
"""

from __future__ import annotations

import hashlib
from typing import Any

from agent_core.compaction_bridge import CHARS_PER_TOKEN
from agent_core.notes import escape_tags
from agent_core.tools.offload import (
    OUTPUT_DIRECTORY,
    _keep_output,
    _write_into_running_sandbox,
)
from specifications.interfaces.session import SessionFilesProtocol

MAX_MESSAGE_CHARS = 80_000
_MIN_MESSAGE_CHARS = 4_000
_WINDOW_SHARE = 0.2


def message_budget(window_tokens: int) -> int:
    """The longest message kept whole in the conversation, in characters."""
    share = int(window_tokens * CHARS_PER_TOKEN * _WINDOW_SHARE)
    return max(_MIN_MESSAGE_CHARS, min(MAX_MESSAGE_CHARS, share))


async def as_read(
    text: str,
    session_id: str,
    window_tokens: int,
    driver: Any = None,
    session_files: SessionFilesProtocol | None = None,
) -> str:
    """The person's ``text`` for the conversation: within the budget, and never able to pose as
    the platform's own words."""
    budget = message_budget(window_tokens)
    if len(text) <= budget:
        return escape_tags(text)
    digest = hashlib.sha256(text.encode(errors="replace")).hexdigest()[:16]
    name = f"message-{digest}.txt"
    path = f"{OUTPUT_DIRECTORY}/{name}"
    relative = path.removeprefix("/workspace/")
    cut = await _keep_output(session_id, relative, text, session_files)
    await _write_into_running_sandbox(driver, session_id, relative, text)
    saved = "without its middle, too large to keep, " if cut else ""
    half = budget // 2
    marker = (
        f"\n\n[... {len(text) - 2 * half:,} of the message's {len(text):,} characters are not shown "
        f"here. The message was saved {saved}to {path}: read the rest with file_read or search "
        "it with grep_search before you rely on it. ...]\n\n"
    )
    return escape_tags(f"{text[:half]}{marker}{text[-half:]}")
