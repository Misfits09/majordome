"""A server's question to the person (MCP elicitation), asked on the question card.

A form's fields are asked one card each. The card has a choice and a text, so what it cannot
show (a link to visit, a long form, nested values) is declined, never guessed. Nothing a server
asks is answered by the model.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

from mcp_types import ElicitResult

from api.services.mcp_listing import bounded_text

MAX_FIELDS = 5
MAX_CHOICES = 20
MAX_QUESTION_CHARS = 1_000
DECLINE = "Decline"

# (question, options, multi-select, recommended) -> (chosen, text), or None when nobody answers.
AskPerson = Callable[
    [str, list[str], bool, str | None], Awaitable[tuple[list[str], str | None] | None]
]


class _Declined(Exception):
    pass


def _choices(spec: dict[str, Any]) -> list[tuple[Any, str]]:
    """(value, label) for each value an enum field takes."""
    node = spec.get("items") if spec.get("type") == "array" else spec
    node = node if isinstance(node, dict) else {}
    if titled := node.get("oneOf") or node.get("anyOf"):
        return [(o.get("const"), str(o.get("title") or o.get("const"))) for o in titled]
    names = node.get("enumNames") or []
    return [
        (value, str(names[i] if i < len(names) else value))
        for i, value in enumerate(node.get("enum") or [])
    ]


def _typed(kind: str, text: str) -> Any:
    if kind == "string":
        return text
    try:
        return int(text) if kind == "integer" else float(text)
    except ValueError as err:
        raise _Declined from err


async def _field(ask: AskPerson, question: str, spec: dict[str, Any]) -> Any:
    kind = str(spec.get("type") or "string")
    if kind == "boolean":
        options, multi = [("yes", "Yes"), ("no", "No")], False
    else:
        options, multi = _choices(spec), kind == "array"
    if len(options) > MAX_CHOICES or (kind == "array" and not options):
        raise _Declined
    labels = [bounded_text(label, 200) for _, label in options]
    # A free answer is typed on the card; nothing is preselected on a multi-select one.
    answer = await ask(question, [*labels, DECLINE], multi or not options, None)
    if answer is None:
        raise _Declined
    chosen, text = answer
    if DECLINE in chosen:
        raise _Declined
    picked = [value for value, label in options if bounded_text(label, 200) in chosen]
    if options:
        if not picked:
            raise _Declined
        if kind == "boolean":
            return picked[0] == "yes"
        return picked if multi else picked[0]
    if not (text or "").strip():
        raise _Declined
    return _typed(kind, str(text).strip())


async def _form(ask: AskPerson, question: str, schema: dict[str, Any]) -> dict[str, Any]:
    fields = schema.get("properties") or {}
    if not fields:
        answer = await ask(question, ["Accept", DECLINE], False, None)
        if answer is None or "Accept" not in answer[0]:
            raise _Declined
        return {}
    content: dict[str, Any] = {}
    for name, spec in fields.items():
        label = str(spec.get("title") or name)
        about = str(spec.get("description") or "")
        asked = f"{question}\n\n{label}" + (f": {about}" if about else "")
        content[name] = await _field(ask, bounded_text(asked, MAX_QUESTION_CHARS * 2), spec)
    return content


async def answer_elicitation(server: str, params: Any, ask: AskPerson | None) -> ElicitResult:
    """What the server is told: the person's answer, or that it was declined."""
    schema = getattr(params, "requested_schema", None)
    fields = (schema or {}).get("properties") or {}
    if ask is None or schema is None or len(fields) > MAX_FIELDS:
        return ElicitResult(action="decline")
    question = f"The server '{server}' asks: {bounded_text(params.message, MAX_QUESTION_CHARS)}"
    try:
        content = await _form(ask, question, schema)
    except _Declined:
        return ElicitResult(action="decline")
    return ElicitResult(action="accept", content=content)
