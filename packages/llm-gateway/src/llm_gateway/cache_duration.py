"""How long a provider keeps a prompt cached, for those that let the caller choose.

Claude forgets a cached prompt after five minutes without a request, or an hour when asked: a
session that waits twelve minutes for CI then reads its conversation instead of writing it again.
"""

from __future__ import annotations

import re
from typing import Any

# The Claude API and OpenRouter take a duration; Bedrock and Vertex refuse it on some models.
_TAKES_A_DURATION = re.compile(r"^(?:anthropic/|openrouter/anthropic/|claude-)")
# An hour's write costs 2 times the input price, a five-minute one (what the tables hold) 1.25.
HOUR_CACHE_SURCHARGE = 0.75


def cache_for_an_hour(model: str, kwargs: dict[str, Any]) -> None:
    """Ask for the hour at every breakpoint of the call: a provider refuses a longer duration
    after a shorter one."""
    if not _TAKES_A_DURATION.match(model.strip().lower()):
        return
    blocks = [
        block
        for message in kwargs["messages"]
        if isinstance(message.get("content"), list)
        for block in message["content"]
    ]
    for block in [*blocks, *kwargs.get("tools", ())]:
        if "cache_control" in block:
            block["cache_control"] = {**block["cache_control"], "ttl": "1h"}
