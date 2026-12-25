"""Which repositories an opened one includes as submodules.

``.gitmodules`` is read from the forge, not from the sandbox, where anything could write it. It
still says what its author wants: a repository only vouches for its own owner's, or opening a
stranger's public one would hand out any private repository it names.
"""

from __future__ import annotations

import posixpath
import re
from collections.abc import Awaitable, Callable, Iterable
from urllib.parse import urlsplit

MAX_GITMODULES_CHARS = 64 * 1024
MAX_SUBMODULE_DEPTH = 5
MAX_REPOSITORIES_READ = 50

_URL_LINE = re.compile(r"^[ \t]*url[ \t]*=[ \t]*\"?([^\"\r\n#;]+?)\"?[ \t]*$", re.MULTILINE)
_SCP_LIKE = re.compile(r"^[\w.-]+@([\w.-]+):(.+)$")


def resolve_submodule(parent: str, url: str, web_url: str) -> str | None:
    """The path, on the parent's forge, of the submodule at ``url``; ``None`` elsewhere."""
    scp = _SCP_LIKE.match(url)
    if "://" not in url and not scp:
        if not url.startswith(("./", "../")):
            return None
        path = posixpath.normpath(posixpath.join(parent, url))
    else:
        host, path = (scp.group(1), scp.group(2)) if scp else _split(url)
        forge = urlsplit(web_url)
        if host.lower() != (forge.hostname or "").lower():
            return None
        path = path.strip("/").removeprefix(f"{forge.path.strip('/')}/")
    path = path.strip("/").removesuffix(".git")
    return path.lower() if "/" in path and not path.startswith("..") else None


def _split(url: str) -> tuple[str, str]:
    parts = urlsplit(url)
    return parts.hostname or "", parts.path


def _owner(path: str) -> str:
    """The account, or on GitLab the top-level group, a repository belongs to."""
    return path.split("/", 1)[0].lower()


async def is_submodule(
    wanted: str,
    parents: Iterable[tuple[str, set[str]]],
    web_url: str,
    read: Callable[[str, str], Awaitable[str]],
) -> bool:
    """Whether ``wanted`` is reached from ``parents`` (path and refs) through submodules of the
    same owner.

    ``read(path, ref)`` returns that repository's ``.gitmodules``, "" without one; ref "" is
    the default branch.
    """
    queue = [(path, refs | {""}, 0) for path, refs in parents]
    seen = {path for path, _, _ in queue}
    for path, refs, depth in queue:
        for ref in sorted(refs):
            text = (await read(path, ref))[:MAX_GITMODULES_CHARS]
            for url in _URL_LINE.findall(text):
                child = resolve_submodule(path, url.strip(), web_url)
                if child is None or _owner(child) != _owner(path):
                    continue
                if child == wanted:
                    return True
                if child not in seen and depth + 1 < MAX_SUBMODULE_DEPTH:
                    if len(seen) < MAX_REPOSITORIES_READ:
                        seen.add(child)
                        queue.append((child, {""}, depth + 1))
    return False
