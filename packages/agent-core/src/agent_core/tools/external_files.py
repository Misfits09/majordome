"""Files a borrowed tool (an MCP server's) returns, kept in the workspace."""

from __future__ import annotations

import contextlib
import contextvars
import hashlib
import logging
from collections.abc import Awaitable, Callable, Iterator

from sandbox_driver.blobs import write_bytes

from specifications.interfaces.sandbox import SandboxDriverProtocol

logger = logging.getLogger(__name__)

FILES_FOLDER = "/workspace/.mcp-files"

# Set by the registry around a borrowed tool's call: the sandbox to write to, started on demand.
Target = Callable[[], Awaitable[tuple[SandboxDriverProtocol, str] | None]]
_target: contextvars.ContextVar[Target | None] = contextvars.ContextVar(
    "external_file_target", default=None
)


@contextlib.contextmanager
def keeping_files(target: Target) -> Iterator[None]:
    token = _target.set(target)
    try:
        yield
    finally:
        _target.reset(token)


async def keep_file(name: str, data: bytes) -> str | None:
    """Write ``data`` into the workspace; its path, or ``None`` when it cannot be kept."""
    target = _target.get()
    if target is None:
        return None
    path = f"{FILES_FOLDER}/{hashlib.sha256(data).hexdigest()[:8]}-{name}"
    try:
        found = await target()
        if found is None:
            return None
        await write_bytes(found[0], found[1], path, data)
    except Exception as err:
        logger.warning("Could not keep %s in the workspace: %s", name, err)
        return None
    return path
