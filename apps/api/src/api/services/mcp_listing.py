"""What an MCP server says it offers, read whole and bounded before the model sees it."""

from __future__ import annotations

import hashlib
import json
import logging
import re
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

from mcp import Client

from specifications.interfaces.llm import ToolDefinition

logger = logging.getLogger(__name__)

# A server is read page by page up to these; what is past them is said, never silently dropped.
MAX_LIST_PAGES = 50
MAX_LISTED_TOOLS = 500
# Every description and schema a server gives reaches the model once the tool is loaded.
MAX_DESCRIPTION_CHARS = 4_000
MAX_SCHEMA_CHARS = 16_000
MAX_TOOL_NAME_LENGTH = 64
MAX_SLUG_LENGTH = 40
EMPTY_SCHEMA: dict[str, Any] = {"type": "object", "properties": {}}
_HINTS = ("read_only_hint", "idempotent_hint", "destructive_hint")
# Marks the fingerprint of a tool stored before annotations were kept: of its words alone.
WORDS_ONLY = "words:"


@dataclass(frozen=True)
class ListedTool:
    """One tool of a server, as listed."""

    name: str
    # Already bounded: what the model may be given.
    definition: ToolDefinition
    # Of the whole description, schema and annotations, before any cut.
    fingerprint: str
    read_only: bool = False
    idempotent: bool = False
    # Of the whole description and schema alone.
    words: str = ""


def bounded_text(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    note = f"... [{len(text) - limit:,} more characters cut]"
    return text[:limit] + note


def _without_prose(node: Any) -> Any:
    if isinstance(node, list):
        return [_without_prose(item) for item in node]
    if not isinstance(node, dict):
        return node
    kept: dict[str, Any] = {}
    for key, value in node.items():
        if key == "properties" and isinstance(value, dict):  # its keys are parameter names
            kept[key] = {name: _without_prose(spec) for name, spec in value.items()}
        elif not (key in ("description", "title", "examples") and not isinstance(value, dict)):
            kept[key] = _without_prose(value)
    return kept


def bounded_schema(schema: dict[str, Any]) -> dict[str, Any]:
    """The schema within ``MAX_SCHEMA_CHARS``: whole, else without its prose, else open."""
    if len(json.dumps(schema)) <= MAX_SCHEMA_CHARS:
        return schema
    bare = _without_prose(schema)
    if len(json.dumps(bare)) <= MAX_SCHEMA_CHARS:
        return dict(bare)
    note = "The server's parameter schema was too large to send; pass the arguments it expects."
    return {"type": "object", "additionalProperties": True, "description": note}


def fingerprint(description: str, schema: dict[str, Any], hints: dict[str, bool]) -> str:
    content = json.dumps([description, schema, hints], sort_keys=True, default=str)
    return hashlib.sha256(content.encode()).hexdigest()


def hints_of(annotations: Any) -> dict[str, bool]:
    """The annotations that change what the platform does, from a server's or a stored tool's."""
    if annotations is None:
        return {}
    given = annotations if isinstance(annotations, dict) else annotations.model_dump()
    return {name: True for name in _HINTS if given.get(name) is True}


def listed_tool(
    name: str,
    description: str,
    schema: dict[str, Any] | None,
    hints: dict[str, bool],
    printed: str = "",
) -> ListedTool:
    """A tool from its raw values; ``printed`` is its fingerprint when already known."""
    raw = dict(schema or EMPTY_SCHEMA)
    definition = ToolDefinition(
        name=name,
        description=bounded_text(description, MAX_DESCRIPTION_CHARS),
        parameters_json_schema=bounded_schema(raw),
    )
    return ListedTool(
        name=name,
        definition=definition,
        fingerprint=printed or fingerprint(description, raw, hints),
        read_only=hints.get("read_only_hint", False),
        idempotent=hints.get("idempotent_hint", False),
        words=fingerprint(description, raw, {}),
    )


def sdk_tool(tool: Any) -> ListedTool:
    hints = hints_of(getattr(tool, "annotations", None))
    return listed_tool(tool.name, tool.description or "", tool.input_schema, hints)


async def list_all_tools(client: Client) -> tuple[list[Any], bool]:
    """Every page of the server's tools, and whether it has more than are read."""
    tools: list[Any] = []
    cursor: str | None = None
    for _ in range(MAX_LIST_PAGES):
        page = await (client.list_tools(cursor=cursor) if cursor else client.list_tools())
        tools.extend(page.tools)
        cursor = getattr(page, "next_cursor", None)
        if not cursor or len(tools) >= MAX_LISTED_TOOLS:
            break
    return tools[:MAX_LISTED_TOOLS], bool(cursor) or len(tools) > MAX_LISTED_TOOLS


async def _has_resources(client: Client) -> bool:
    if (await client.list_resources()).resources:
        return True
    return bool((await client.list_resource_templates()).resource_templates)


async def _has_prompts(client: Client) -> bool:
    return bool((await client.list_prompts()).prompts)


async def offered_features(client: Client) -> tuple[str, ...]:
    """What else than tools the server offers: many declare resources and prompts and have
    none, and their tools would only be noise."""
    capabilities = getattr(client, "server_capabilities", None)
    found: list[str] = []
    for name, has in (("resources", _has_resources), ("prompts", _has_prompts)):
        if getattr(capabilities, name, None) is None:
            continue
        try:
            if await has(client):
                found.append(name)
        except Exception as err:  # its tools are offered all the same
            logger.info("MCP server declares %s it cannot list: %s", name, err)
    return tuple(found)


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()[:6]


def bounded_slug(slug: str) -> str:
    """A server's part of its tool names, leaving room for the tool's."""
    if len(slug) <= MAX_SLUG_LENGTH:
        return slug
    return f"{slug[: MAX_SLUG_LENGTH - 7].rstrip('-')}-{_digest(slug)}"


def tool_name(prefix: str, tool: str, *, distinct: bool = False) -> str:
    """``prefix`` and the tool within the providers' 64 characters.

    A longer name loses its middle and gains a digest of the whole, so two tools that differ
    anywhere stay two; ``distinct`` adds the digest to a shorter one that collides.
    """
    safe = re.sub(r"[^a-zA-Z0-9_-]", "_", tool)
    if len(prefix) + len(safe) <= MAX_TOOL_NAME_LENGTH and not distinct:
        return prefix + safe
    room = max(MAX_TOOL_NAME_LENGTH - len(prefix) - 8, 2)
    if len(safe) <= room + 1:
        return f"{prefix}{safe}_{_digest(tool)}"
    head, tail = safe[: room // 2], safe[-(room - room // 2) :]
    return f"{prefix}{head}_{_digest(tool)}_{tail}"[:MAX_TOOL_NAME_LENGTH]


def exact_names_first(tools: Iterable[ListedTool]) -> list[ListedTool]:
    """In an order that does not depend on the server's, the names needing no change first."""
    return sorted(tools, key=lambda t: (re.sub(r"[^a-zA-Z0-9_-]", "_", t.name) != t.name, t.name))
