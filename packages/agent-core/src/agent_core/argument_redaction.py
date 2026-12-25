"""A tool call's arguments and a message's prose as they may be published and stored.

The call itself always runs from what the model sent; every record of it takes these forms.
Arguments are redacted value by value once decoded, never as JSON text, where an escaped line
break would glue a secret to the next line and hide it from every rule.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from dataclasses import replace
from typing import Any

from specifications.interfaces.llm import ChatMessage

Redact = Callable[[str], Any]

# Names that alone say their value is a secret, whatever it looks like.
_SECRET_NAME = re.compile(
    r"(?i)password|passwd|secret|token|api[_-]?key|access[_-]?key|private[_-]?key"
)


def redact_arguments(raw: str, redact: Redact | None) -> str:
    """``raw`` (the call's JSON arguments) without its secrets, unchanged when it holds none."""
    if redact is None or not isinstance(raw, str):
        return raw
    parsed = _parsed(raw)
    if not isinstance(parsed, dict | list):
        return _text(redact(raw))
    cleaned = redact_value(parsed, redact)
    return raw if cleaned == parsed else json.dumps(cleaned, ensure_ascii=False)


def redact_value(value: Any, redact: Redact, key: str = "") -> Any:
    """``value`` (decoded JSON) with every string in it redacted."""
    if isinstance(value, dict):
        return {name: redact_value(item, redact, str(name)) for name, item in value.items()}
    if isinstance(value, list):
        return [redact_value(item, redact, key) for item in value]
    if not isinstance(value, str):
        return value
    cleaned = _text(redact(value))
    # A value that only its name gives away: ``{"password": "…"}``.
    if cleaned == value and _SECRET_NAME.search(key):
        pair = json.dumps({key: value})
        if _text(redact(pair)) != pair:
            return "[REDACTED:argument]"
    return cleaned


def redacted_for_storage(
    message: ChatMessage, redact: Redact | None, redact_prose: Redact | None
) -> ChatMessage:
    """An assistant ``message`` as the transcript keeps it: the arguments of its calls redacted,
    and its prose stripped of the secrets no ordinary text holds.

    Signed reasoning blocks are left as they are: the provider refuses a rewritten one.
    """
    if message.role != "assistant":
        return message
    if redact_prose is not None:
        message = replace(
            message,
            content=_text(redact_prose(message.content)) if message.content else message.content,
            reasoning=_text(redact_prose(message.reasoning))
            if message.reasoning
            else message.reasoning,
        )
    if redact is None or not message.tool_calls:
        return message
    calls = []
    for call in message.tool_calls:
        function = call.get("function") if isinstance(call, dict) else None
        if isinstance(function, dict) and isinstance(function.get("arguments"), str):
            safe = redact_arguments(function["arguments"], redact)
            call = {**call, "function": {**function, "arguments": safe}}
        calls.append(call)
    return replace(message, tool_calls=calls)


def redacted_for_checkpoint(
    message: ChatMessage, redact: Redact | None, redact_prose: Redact | None
) -> ChatMessage:
    """``message`` as a compaction checkpoint keeps it. A checkpoint also holds the summary of
    earlier steps, under another role, so every message's content is stripped."""
    message = redacted_for_storage(message, redact, redact_prose)
    if redact_prose is None or message.role == "assistant" or not message.content:
        return message
    return replace(message, content=_text(redact_prose(message.content)))


def _text(result: Any) -> str:
    return str(result[0] if isinstance(result, tuple) else result)


def _parsed(text: str) -> Any:
    try:
        return json.loads(text)
    except (json.JSONDecodeError, RecursionError):
        return None
