"""Compact rendering of structured JSON tool results (GitHub, Atlassian, MCP).

JSON is rendered as concise YAML-like text. Only forge and ticket results also lose their
nulls, empties and metadata noise, and the result says what was left out: anywhere else a key
named ``schema`` or a null is the data the agent asked for.
"""

from __future__ import annotations

import json
import re
from typing import Any

# Whose JSON is mostly metadata: the platform's forge tools and forge or ticket MCP servers.
_FORGE_OR_TICKET_TOOL = re.compile(
    r"forge_(?:change_request|ci|issues)|github_\w+|"
    r"mcp__\w*?(?:github|gitlab|jira|atlassian|linear|confluence)[\w-]*__.+",
    re.IGNORECASE,
)
EMPTY_FIELDS = "null or empty fields"

# Metadata keys that add token weight without assisting agent reasoning
_NOISY_KEYS = frozenset(
    {
        "avatarUrls",
        "avatar_url",
        "gravatar_id",
        "iconUrl",
        "self",
        "expand",
        "operations",
        "versionedRepresentations",
        "node_id",
        "_links",
        "links",
        "diff_url",
        "patch_url",
        "issue_url",
        "commits_url",
        "review_comments_url",
        "statuses_url",
        "comments_url",
        "events_url",
        "html_url",
        "author_association",
        "reactions",
        "watchers_count",
        "stargazers_count",
        "open_issues_count",
        "forks_count",
        "timetracking",
        "workratio",
        "schema",
        "names",
    }
)


def is_noisy_source(tool_name: str) -> bool:
    return _FORGE_OR_TICKET_TOOL.fullmatch(tool_name) is not None


def _empty(value: Any) -> bool:
    return value is None or value == "" or value == [] or value == {}


def clean_structured_data(data: Any, removed: set[str] | None = None) -> Any:
    """Recursively prune nulls, empties, and noisy metadata keys from data structures.

    ``removed`` collects the names of the keys left out, and whether empty values were.
    """
    removed = set() if removed is None else removed
    if isinstance(data, dict):
        cleaned: dict[str, Any] = {}
        for key, val in data.items():
            if key in _NOISY_KEYS:
                removed.add(key)
                continue
            child = clean_structured_data(val, removed)
            if _empty(child):
                removed.add(EMPTY_FIELDS)
            else:
                cleaned[key] = child
        return cleaned if cleaned else None
    if isinstance(data, list):
        cleaned_list = [clean_structured_data(item, removed) for item in data]
        kept = [child for child in cleaned_list if not _empty(child)]
        if len(kept) < len(data):
            removed.add(EMPTY_FIELDS)
        return kept
    return data


def _scalar(value: Any) -> str:
    if value is None or isinstance(value, bool) or value == {} or value == []:
        return json.dumps(value)
    return str(value)


def format_yaml_like(data: Any, indent: int = 0) -> str:
    """Render dict/list as clean, concise YAML-like text without JSON punctuation overhead."""
    prefix = "  " * indent
    if isinstance(data, dict):
        lines: list[str] = []
        for key, val in data.items():
            if isinstance(val, (dict, list)) and val:
                lines.append(f"{prefix}{key}:")
                lines.append(format_yaml_like(val, indent + 1))
            else:
                lines.append(f"{prefix}{key}: {_scalar(val)}")
        return "\n".join(lines)
    if isinstance(data, list):
        lines = []
        for item in data:
            if isinstance(item, (dict, list)) and item:
                lines.append(f"{prefix}-")
                lines.append(format_yaml_like(item, indent + 1))
            else:
                lines.append(f"{prefix}- {_scalar(item)}")
        return "\n".join(lines)
    return f"{prefix}{_scalar(data)}"


def compact_structured_payload(text: str, removed: set[str] | None = None) -> str:
    """If ``text`` is JSON, render it as compact text; otherwise return it as-is.

    Nothing is dropped unless ``removed`` is given: then noise is pruned and named in it.
    """
    stripped = text.strip()
    if not (
        (stripped.startswith("{") and stripped.endswith("}"))
        or (stripped.startswith("[") and stripped.endswith("]"))
    ):
        return text
    try:
        parsed = json.loads(stripped)
    except Exception:
        return text

    left_out: set[str] = set()
    if removed is not None:
        parsed = clean_structured_data(parsed, left_out)
        if parsed is None:
            parsed = {}
    rendered = format_yaml_like(parsed) if parsed != {} else "{}"
    if len(rendered) >= len(text):
        return text
    if removed is not None:
        removed.update(left_out)
    return rendered
