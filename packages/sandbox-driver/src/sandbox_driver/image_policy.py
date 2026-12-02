"""When a driver pulls an image again."""

from __future__ import annotations


def pull_policy_for(image: str) -> str:
    """``IfNotPresent`` for an image pinned by digest or by a version tag, ``Always`` for a
    moving tag (``dev``, ``latest``, a branch).

    Kubernetes pulls only ``:latest`` again by default, so a node would keep the first
    ``:dev`` it saw and run stale tools; ``Always`` re-checks the manifest and reuses the
    layers it already has.
    """
    if "@sha256:" in image:
        return "IfNotPresent"
    name = image.rsplit("/", 1)[-1]
    tag = name.split(":", 1)[1] if ":" in name else "latest"
    return "IfNotPresent" if tag.lstrip("v")[:1].isdigit() else "Always"
