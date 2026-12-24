"""A tool call's arguments as they may be published and stored: redacted, and still JSON.

The call itself always runs from what the model sent; every record of it takes this form.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import replace
from typing import Any

from specifications.interfaces.llm import ChatMessage

Redact = Callable[[str], Any]


def redact_arguments(raw: str, redact: Redact | None) -> str:
    """``raw`` (the call's JSON arguments) without its secrets."""
    if redact is None or not isinstance(raw, str):
        return raw
    cleaned = _text(redact(raw))
    if cleaned == raw or _parsed(cleaned) is not None or (parsed := _parsed(raw)) is None:
        return cleaned
    # A pattern ran past the end of a string: redact value by value to keep the structure.
    return json.dumps(_walk(parsed, redact))


def redacted_calls(message: ChatMessage, redact: Redact | None) -> ChatMessage:
    """``message`` with the arguments of the calls it makes redacted, for storage."""
    if redact is None or message.role != "assistant" or not message.tool_calls:
        return message
    calls = []
    for call in message.tool_calls:
        function = call.get("function") if isinstance(call, dict) else None
        if isinstance(function, dict) and isinstance(function.get("arguments"), str):
            safe = redact_arguments(function["arguments"], redact)
            call = {**call, "function": {**function, "arguments": safe}}
        calls.append(call)
    return replace(message, tool_calls=calls)


def _text(result: Any) -> str:
    return str(result[0] if isinstance(result, tuple) else result)


def _parsed(text: str) -> Any:
    try:
        return json.loads(text)
    except (json.JSONDecodeError, RecursionError):
        return None


def _walk(value: Any, redact: Redact, key: str = "") -> Any:
    if isinstance(value, dict):
        return {name: _walk(item, redact, str(name)) for name, item in value.items()}
    if isinstance(value, list):
        return [_walk(item, redact, key) for item in value]
    if not isinstance(value, str):
        return value
    cleaned = _text(redact(value))
    # A value that only its name gives away: ``{"password": "…"}``.
    pair = json.dumps({key: value})
    if key and cleaned == value and _text(redact(pair)) != pair:
        return "[REDACTED:argument]"
    return cleaned
