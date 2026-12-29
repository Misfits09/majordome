"""What an MCP server returns, resources and prompts included, as the agent reads it."""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import posixpath
import re
from dataclasses import dataclass
from typing import Any

from agent_core.context import current_execution_ctx
from agent_core.tools.clamp import clamp_output
from agent_core.tools.external_files import keep_file
from agent_core.tools.images import MAX_IMAGE_BYTES, MAX_IMAGES_PER_TURN, sniff_mime
from mcp import Client

from api.services.mcp_listing import bounded_text
from specifications.interfaces.llm import AttachmentRef, ToolDefinition

# What the model sees is bounded by the dispatcher, which offloads any result past the
# organization's threshold to a file and keeps its head and tail. Clamping here first cut a
# one-line JSON answer (Prometheus, most APIs) to 2,000 characters before it could be saved, so
# this only bounds what a server can make the platform hold: the session file limit (4 MiB).
MAX_RESULT_CHARS = 4 * 1024 * 1024
MAX_FILES_PER_RESULT = 10
MAX_ENTRIES = 100
MAX_ENTRY_CHARS = 300


@dataclass(frozen=True)
class Binary:
    name: str
    mime: str
    data: bytes


def _file_name(uri: str, mime: str) -> str:
    base = posixpath.basename(str(uri).split("?", 1)[0].rstrip("/"))
    safe = re.sub(r"[^A-Za-z0-9._-]+", "-", base).strip(".-")[-80:]
    if safe:
        return safe
    extension = re.sub(r"[^a-z0-9]", "", mime.rsplit("/", 1)[-1].lower())[:8]
    return f"content.{extension or 'bin'}"


def _decoded(encoded: str) -> bytes | None:
    try:
        return base64.b64decode(encoded, validate=False)
    except (binascii.Error, ValueError):
        return None


def _block(block: Any, files: list[Binary]) -> str:
    """One content block as text; its bytes, if any, are added to ``files``."""
    kind = getattr(block, "type", "content")
    if (text := getattr(block, "text", None)) is not None:
        return str(text)
    if kind == "resource_link":
        about = getattr(block, "description", None)
        line = f"[Link: {block.name} <{block.uri}>]"
        return f"{line} {bounded_text(str(about), MAX_ENTRY_CHARS)}" if about else line
    if kind == "resource":
        resource = block.resource
        if getattr(resource, "text", None) is not None:
            return f"[Resource <{resource.uri}>]\n{_contents(resource, files)}"
        return _contents(resource, files)
    if kind in ("image", "audio"):
        return _binary(block.data, kind, block.mime_type, files)
    return f"[{kind} content]"


def _binary(encoded: str, source: str, mime: str | None, files: list[Binary]) -> str:
    mime = str(mime or "application/octet-stream")[:100]
    data = _decoded(encoded)
    if data is None:
        return f"[{mime} content that could not be decoded]"
    files.append(Binary(_file_name(source, mime), mime, data))
    return f"[Attachment {len(files)}: {files[-1].name} ({mime}, {len(data):,} bytes)]"


def _contents(resource: Any, files: list[Binary]) -> str:
    if (text := getattr(resource, "text", None)) is not None:
        return str(text)
    return _binary(resource.blob, str(resource.uri), resource.mime_type, files)


def _bounded_result(text: str) -> str:
    if len(text) <= MAX_RESULT_CHARS:
        return text
    cut = len(text) - MAX_RESULT_CHARS
    note = f"[{cut:,} characters cut: the result exceeded {MAX_RESULT_CHARS:,}]"
    return f"{text[:MAX_RESULT_CHARS]}\n... {note}"


def render_result(result: Any, files: list[Binary] | None = None) -> str:
    """Flatten an MCP ``CallToolResult`` into text for the model, collecting its binaries."""
    files = [] if files is None else files
    parts = [_block(block, files) for block in getattr(result, "content", None) or []]
    if not parts and getattr(result, "structured_content", None):
        parts.append(json.dumps(result.structured_content, ensure_ascii=False, default=str))
    text = "\n".join(parts) or "(no output)"
    if getattr(result, "is_error", False):
        return clamp_output(f"MCP tool error: {text}")
    return _bounded_result(text)


def _show_image(number: int, file: Binary) -> str | None:
    """Queue an image for the model's next step; ``None`` when it cannot be shown."""
    ctx = current_execution_ctx.get()
    mime = sniff_mime(file.data)
    if ctx is None or mime is None or len(file.data) > MAX_IMAGE_BYTES:
        return None
    reference = AttachmentRef(
        name=file.name,
        mime=mime,
        sha256=hashlib.sha256(file.data).hexdigest(),
        size=len(file.data),
        workspace_path="",
        is_image=True,
        data=file.data,
    )
    queue = ctx.turn_images
    queue[:] = [a for a in queue if a.sha256 != reference.sha256]
    queue.append(reference)
    del queue[:-MAX_IMAGES_PER_TURN]
    return f"[Attachment {number} is an image: you see it with your next step]"


async def deliver(files: list[Binary]) -> str:
    """Show the images to the model and save the other files to the workspace."""
    lines: list[str] = []
    for number, file in enumerate(files[:MAX_FILES_PER_RESULT], start=1):
        if shown := _show_image(number, file):
            lines.append(shown)
        elif path := await keep_file(file.name, file.data):
            lines.append(f"[Attachment {number} saved to {path}]")
        else:
            lines.append(f"[Attachment {number} could not be saved: there is no workspace for it]")
    if len(files) > MAX_FILES_PER_RESULT:
        lines.append(f"[{len(files) - MAX_FILES_PER_RESULT} more attachments were not kept]")
    return "\n".join(lines)


# --- resources and prompts --------------------------------------------------------------------


def _schema(**properties: dict[str, Any]) -> dict[str, Any]:
    required = [name for name, spec in properties.items() if not spec.pop("optional", False)]
    return {"type": "object", "properties": properties, "required": required}


# Offered as tools of a server that has them, so they load and are permitted like its others.
FEATURE_TOOLS: dict[str, tuple[ToolDefinition, ...]] = {
    "resources": (
        ToolDefinition(
            name="list_resources",
            description="List the documents and records this server offers, with their URIs.",
            parameters_json_schema=_schema(),
        ),
        ToolDefinition(
            name="read_resource",
            description="Read one of this server's resources by its URI.",
            parameters_json_schema=_schema(uri={"type": "string"}),
        ),
    ),
    "prompts": (
        ToolDefinition(
            name="list_prompts",
            description="List the prompt templates this server offers, with their arguments.",
            parameters_json_schema=_schema(),
        ),
        ToolDefinition(
            name="get_prompt",
            description="Get one of this server's prompt templates, filled with the arguments.",
            parameters_json_schema=_schema(
                name={"type": "string"}, arguments={"type": "object", "optional": True}
            ),
        ),
    ),
}


def _entry(*parts: Any) -> str:
    text = " - ".join(str(p).replace("\n", " ") for p in parts if p)
    return f"- {bounded_text(text, MAX_ENTRY_CHARS)}"


async def _pages(fetch: Any, field: str) -> tuple[list[Any], bool]:
    found: list[Any] = []
    cursor: str | None = None
    for _ in range(10):
        page = await (fetch(cursor=cursor) if cursor else fetch())
        found.extend(getattr(page, field))
        cursor = page.next_cursor
        if not cursor or len(found) >= MAX_ENTRIES:
            break
    return found[:MAX_ENTRIES], bool(cursor) or len(found) > MAX_ENTRIES


def _listing(lines: list[str], more: bool, nothing: str) -> str:
    if more:
        lines.append(f"[only the first {MAX_ENTRIES} are listed]")
    return "\n".join(lines) or nothing


async def _list_resources(client: Client) -> str:
    resources, more = await _pages(client.list_resources, "resources")
    lines = [_entry(f"<{r.uri}>", r.name, r.mime_type, r.description) for r in resources]
    templates, _ = await _pages(client.list_resource_templates, "resource_templates")
    lines += [_entry(f"<{t.uri_template}> (template)", t.name, t.description) for t in templates]
    return _listing(lines, more, "The server offers no resources.")


async def _list_prompts(client: Client) -> str:
    prompts, more = await _pages(client.list_prompts, "prompts")
    lines = [
        _entry(
            p.name,
            ", ".join(f"{a.name}{'' if a.required else '?'}" for a in p.arguments or []),
            p.description,
        )
        for p in prompts
    ]
    return _listing(lines, more, "The server offers no prompts.")


async def use_feature(
    client: Client, tool: str, arguments: dict[str, Any], files: list[Binary]
) -> str:
    """One call of a tool of ``FEATURE_TOOLS``."""
    if tool == "list_resources":
        return await _list_resources(client)
    if tool == "list_prompts":
        return await _list_prompts(client)
    if tool == "read_resource":
        read = await client.read_resource(str(arguments.get("uri") or ""))
        parts = [_contents(c, files) for c in read.contents]
        return _bounded_result("\n".join(parts) or "(empty)")
    given = {str(k): str(v) for k, v in (arguments.get("arguments") or {}).items()}
    prompt = await client.get_prompt(str(arguments.get("name") or ""), given or None)
    parts = [f"{m.role}: {_block(m.content, files)}" for m in prompt.messages]
    return _bounded_result("\n\n".join(parts) or "(empty)")
