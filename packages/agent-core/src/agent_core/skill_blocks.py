"""Recognising a skill's instructions in a conversation, for pruning and compaction.

A leaf module (no other agent-core import) because the context manager, which every other module
builds on, must leave these messages whole; ``standing`` holds the rest of the skills' handling.
"""

from __future__ import annotations

import re
from collections.abc import Sequence

SKILL_RESULT_PREFIX = '<skill name="'
# The lead of a cut skill's remainder (``standing.skill_remainder``), which is instructions too.
SKILL_CONTINUATION_PREFIX = '[skill "'
SKILL_TOOL = "execute_skill"
# All skills in effect together, in characters; past it the longest-unused one is dropped.
SKILL_BUDGET_CHARS = 30_000
_SKILL_BLOCK = re.compile(r'<skill name="([^"]+)">\n[\s\S]*?\n</skill>')


def is_skill_result(tool_name: str, content: str | None) -> bool:
    """Whether a tool result is a skill's instructions, which pruning must leave whole."""
    return tool_name == SKILL_TOOL and (content or "").startswith(SKILL_RESULT_PREFIX)


def is_skill_text(tool_name: str, content: str | None) -> bool:
    """Whether a tool result carries a skill's instructions, its block or its remainder.

    The offload consults this, not ``is_skill_result``: a remainder is as long as the block it
    completes, and cutting it would drop the very instructions the agent asked again for. Pruning
    keeps using ``is_skill_result``, so a remainder is pruned like any other result and the agent
    loads the skill again when it needs it.
    """
    if tool_name != SKILL_TOOL:
        return False
    text = content or ""
    return text.startswith(SKILL_RESULT_PREFIX) or text.startswith(SKILL_CONTINUATION_PREFIX)


def skill_blocks(texts: Sequence[str], budget: int = SKILL_BUDGET_CHARS) -> dict[str, str]:
    """The ``<skill>`` blocks in ``texts``, by skill, the last occurrence of each winning, newest
    first, within ``budget`` characters."""
    found: dict[str, str] = {}
    for text in texts:
        for match in _SKILL_BLOCK.finditer(text or ""):
            found.pop(match.group(1), None)
            found[match.group(1)] = match.group(0)
    kept: dict[str, str] = {}
    used = 0
    for name, block in reversed(list(found.items())):
        if used + len(block) > budget:
            continue
        kept[name] = block
        used += len(block)
    return kept
