"""Whether a comment on a forge speaks to the agent."""

from __future__ import annotations

import os
import re

_COMMANDS = ("/agent", "/fix", "/review")
_NAMES = ("majordome", "bot")


def addresses_agent(text: str) -> bool:
    """``@majordome``, the GitHub App's own name, or a command, as a word of its own: a path such
    as ``src/fixtures`` is not ``/fix``."""
    names = {*_NAMES, os.getenv("GITHUB_APP_SLUG", "").strip().lower()} - {""}
    spoken = "|".join([*(f"@{re.escape(n)}" for n in sorted(names)), *map(re.escape, _COMMANDS)])
    return re.search(rf"(?<![\w/.@-])(?:{spoken})(?![\w/-])", text.lower()) is not None
