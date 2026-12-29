"""A repository that was renamed or transferred: its forge answers its old address with a
redirect. The gateway follows it on the same server only, and sends git to the new name through
itself, so the new name meets every check the old one did."""

from __future__ import annotations

from urllib.parse import urljoin, urlsplit


def moved_path(upstream_url: str, web_url: str, location: str, suffix: str) -> str | None:
    """The new repository path ``location`` points at, or ``None`` when it leaves the forge."""
    asked, target = urlsplit(upstream_url), urlsplit(urljoin(upstream_url, location))
    if (target.scheme, target.netloc.lower()) != (asked.scheme, asked.netloc.lower()):
        return None
    prefix = urlsplit(web_url).path.rstrip("/")
    if not target.path.startswith(f"{prefix}/") or not target.path.endswith(f"/{suffix}"):
        return None
    return target.path.removeprefix(prefix).removesuffix(f"/{suffix}")
