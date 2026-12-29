"""The tools of a server as they were accepted, and what has changed since.

A server somebody approved can be changed or taken over later, and its descriptions are read by
the model as instructions. So what each tool said is remembered the first time it is listed. A
tool that says something else is *held* (on a shared server the agent is not given it, unless the
organization only wants a warning) until a manager accepts it; a new or removed tool is only
pointed out.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from typing import Any

from sqlalchemy import select

from api.db.models import McpServerEntityModel
from api.services.mcp_listing import (
    MAX_DESCRIPTION_CHARS,
    WORDS_ONLY,
    ListedTool,
    bounded_text,
)

# What an organization does with a changed tool of a shared server.
BLOCK = "block"
WARN = "warn"
# Fingerprints accepted per tool (accounts can be shown different words) and tools remembered.
MAX_PINS_PER_TOOL = 20
MAX_REMEMBERED_TOOLS = 2_000


def reviewed(
    review: Mapping[str, Any],
    tools: Sequence[ListedTool],
    *,
    complete: bool,
    features: Sequence[str] | None = None,
) -> tuple[dict[str, Any], set[str]]:
    """The review after this listing, and the listed tools that say something not accepted.

    ``complete`` is whether the listing is everything the server offers to everyone (not cut,
    and not one member's view of it), which is what tells a removed tool from an unlisted one.
    """
    first = "pins" not in review
    pins = {name: list(prints) for name, prints in (review.get("pins") or {}).items()}
    held = dict(review.get("held") or {})
    added = list(review.get("added") or [])
    changed: set[str] = set()
    for tool in tools:
        known = pins.get(tool.name)
        if known is None:
            pins[tool.name] = [tool.fingerprint]
            if not first:
                added.append(tool.name)
        elif tool.fingerprint not in known and known != [WORDS_ONLY + tool.words]:
            changed.add(tool.name)
            schema = json.dumps(tool.definition.parameters_json_schema)
            held[tool.name] = {
                "fingerprint": tool.fingerprint,
                "description": tool.definition.description,
                "parameters": bounded_text(schema, MAX_DESCRIPTION_CHARS),
            }
        else:
            if tool.fingerprint not in known:
                # The first whole listing of words accepted before annotations were kept.
                pins[tool.name] = [*known, tool.fingerprint]
            if complete:
                held.pop(tool.name, None)
    listed = {tool.name for tool in tools}
    gone = [name for name in review.get("gone") or [] if name not in listed]
    removed = list(review.get("removed") or [])
    if complete and listed:
        removed = sorted(n for n in pins if n not in listed and n not in gone)
        held = {name: entry for name, entry in held.items() if name in listed}
    excess = max(len(pins) - MAX_REMEMBERED_TOOLS, 0)
    for name in [n for n in pins if n not in listed][:excess]:
        del pins[name]
    updated: dict[str, Any] = {
        "pins": pins,
        "held": held,
        "added": [n for n in dict.fromkeys(added) if n in pins][-MAX_REMEMBERED_TOOLS:],
        "removed": removed,
        "gone": gone,
        "features": list(features if features is not None else review.get("features") or []),
        "truncated": bool(review.get("truncated")),
    }
    return updated, changed


def accepted(review: Mapping[str, Any], changes: Mapping[str, str]) -> dict[str, Any]:
    """The review once a manager accepted ``changes`` (tool name -> the fingerprint they saw)
    and saw which tools were added and removed."""
    pins = {name: list(prints) for name, prints in (review.get("pins") or {}).items()}
    held = dict(review.get("held") or {})
    for name, print_ in changes.items():
        entry = held.get(name)
        if entry is None or entry["fingerprint"] != print_:
            continue
        pins[name] = [*pins.get(name, []), print_][-MAX_PINS_PER_TOOL:]
        del held[name]
    gone = [*(review.get("gone") or []), *(review.get("removed") or [])]
    return {
        **review,
        "pins": pins,
        "held": held,
        "added": [],
        "removed": [],
        "gone": list(dict.fromkeys(gone))[-MAX_REMEMBERED_TOOLS:],
    }


def changes_view(review: Mapping[str, Any] | None) -> dict[str, Any] | None:
    """What a manager is shown, or ``None`` when nothing changed."""
    review = review or {}
    held = [
        {
            "name": name,
            "description": bounded_text(entry["description"], MAX_DESCRIPTION_CHARS),
            "parameters": entry["parameters"],
            "fingerprint": entry["fingerprint"],
        }
        for name, entry in sorted((review.get("held") or {}).items())
    ]
    added, removed = review.get("added") or [], review.get("removed") or []
    if not (held or added or removed):
        return None
    return {"changed": held, "added": added, "removed": removed}


async def record_listing(
    db_mgr: Any,
    memory: dict[str, dict[str, Any]],
    org_id: str,
    server_id: str,
    tools: Sequence[ListedTool],
    *,
    complete: bool,
    truncated: bool | None = None,
    features: Sequence[str] | None = None,
) -> None:
    """Note a listing on the server, under its row lock."""

    def updated(current: Mapping[str, Any] | None) -> dict[str, Any]:
        review, _ = reviewed(current or {}, tools, complete=complete, features=features)
        if truncated is not None:
            review["truncated"] = truncated
        return review

    if db_mgr is None:
        record = memory.get(server_id)
        if record is not None and record.get("org_id") == org_id:
            record["tool_review"] = updated(record.get("tool_review"))
        return
    async with db_mgr.session(tenant_org_id=org_id) as session:
        entity = (
            await session.execute(
                select(McpServerEntityModel)
                .where(McpServerEntityModel.id == server_id, McpServerEntityModel.org_id == org_id)
                .with_for_update()
            )
        ).scalar_one_or_none()
        if entity is None:
            return
        review = updated(entity.tool_review)
        if review != entity.tool_review:
            entity.tool_review = review
            await session.commit()


__all__ = ["BLOCK", "WARN", "accepted", "changes_view", "record_listing", "reviewed"]
