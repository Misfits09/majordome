"""What Slack accepts in a message, and what text must not do to the people who read it.

Slack refuses a whole message over one of these limits, so everything written by a model or
quoted from elsewhere is cut here, saying what was cut, and cannot notify a whole channel
unless the organization allows it. User group mentions are left alone: the agent is told how to
write them.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from typing import Any

SECTION_CHARS = 3000
MAX_BLOCKS = 50
# Slack reads these as a notification of everyone in the channel, wherever they stand in the
# text, a quoted file or a code block included.
_BROADCAST = re.compile(r"<!(?=here\b|channel\b|everyone\b)")


def clip(text: str, limit: int) -> str:
    """``text`` within ``limit`` characters, its end replaced by how much was left out."""
    if len(text) <= limit:
        return text
    kept = max(0, limit - 60)
    return f"{text[:kept].rstrip()}\n… [cut: {len(text) - kept} more characters]"


def without_broadcasts(text: str) -> str:
    """``text`` shown as written, without notifying a whole channel."""
    return _BROADCAST.sub("&lt;!", text)


def quiet_blocks(blocks: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    """Block Kit blocks an agent wrote, notifying nobody at large: rich text has elements that
    do it without any such text."""

    def clean(value: Any) -> Any:
        if isinstance(value, str):
            return without_broadcasts(value)
        if isinstance(value, list):
            return [clean(item) for item in value]
        if not isinstance(value, dict):
            return value
        if value.get("type") == "broadcast":
            return {"type": "text", "text": f"@{value.get('range') or 'channel'}"}
        return {key: clean(item) for key, item in value.items()}

    return [clean(block) for block in blocks]
