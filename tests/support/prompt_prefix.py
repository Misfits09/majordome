"""What two requests have in common from their first byte: what a provider serves from its cache."""

from __future__ import annotations

from collections.abc import Sequence
from itertools import pairwise
from typing import Any


def _content(message: Any) -> tuple[Any, ...]:
    """A message without its cache breakpoint, which moves to the last message of every request."""
    return (
        message.role,
        message.content,
        message.tool_calls,
        message.tool_call_id,
        message.reasoning_blocks,
    )


def _shared(earlier: Sequence[Any], later: Sequence[Any]) -> int:
    count = 0
    for before, after in zip(earlier, later, strict=False):
        if before != after:
            break
        count += 1
    return count


def shared_prefix(earlier: Any, later: Any) -> int:
    """How many leading messages two requests have in common."""
    return _shared([_content(m) for m in earlier.messages], [_content(m) for m in later.messages])


def shared_tools(earlier: Any, later: Any) -> int:
    """How many leading tool definitions they have in common."""
    return _shared(earlier.tools, later.tools)


def assert_each_extends_the_one_before(requests: Sequence[Any]) -> None:
    for number, (earlier, later) in enumerate(pairwise(requests), 2):
        assert shared_prefix(earlier, later) == len(earlier.messages), f"messages of {number}"
        assert shared_tools(earlier, later) == len(earlier.tools), f"tools of request {number}"
