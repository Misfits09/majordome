"""Serving bytes the agent wrote or somebody uploaded, on the cockpit's own origin.

The web app proxies the API, so a document opened from it would run with the reader's session.
Three locks, each enough alone: the ``sandbox`` policy (no script, an origin of its own), a type
the browser may not second-guess, and a download instead of a page for anything but an image.
"""

from __future__ import annotations

from urllib.parse import quote

from fastapi import Response

# Shown in place. SVG is a document that may carry script: the sandbox policy covers it.
_SHOWN_IN_PLACE = frozenset(
    {
        "image/png",
        "image/jpeg",
        "image/gif",
        "image/webp",
        "image/bmp",
        "image/svg+xml",
        "image/x-icon",
    }
)


def _essence(media_type: str) -> str:
    return media_type.split(";", 1)[0].strip().lower()


def is_image(media_type: str) -> bool:
    return _essence(media_type) in _SHOWN_IN_PLACE


def raster_image_type(media_type: str) -> str | None:
    """The bare type of an image that is no document, so harmless even as a ``blob:`` page of the
    cockpit (which no response header protects); ``None`` for SVG and anything else."""
    essence = _essence(media_type)
    return essence if essence in _SHOWN_IN_PLACE - {"image/svg+xml"} else None


def untrusted_response(content: bytes | str, media_type: str, filename: str = "") -> Response:
    headers = {"content-security-policy": "sandbox", "x-content-type-options": "nosniff"}
    if not is_image(media_type):
        name = f"; filename*=utf-8''{quote(filename, safe='')}" if filename else ""
        headers["content-disposition"] = f"attachment{name}"
    return Response(content=content, media_type=media_type, headers=headers)
