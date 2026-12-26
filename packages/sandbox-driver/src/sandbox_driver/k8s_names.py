"""How a session's Kubernetes objects are named, and how one is traced back to its session."""

from __future__ import annotations

import hashlib
import re
from typing import Any

SESSION_LABEL = "agent.session.id"
# The raw session id of a claim or pod: its label is a sanitized, shortened form of it.
SESSION_ID_ANNOTATION = "majordome.fly/session-id"


def shortened_name(value: str) -> str:
    """An RFC 1123 name of at most 50 characters; two long ids may share one."""
    cleaned = re.sub(r"[^a-z0-9-]", "-", value.lower()).strip("-")
    return (cleaned or "session")[:50]


def object_name(session_id: str) -> str:
    """The shortened id, or when that loses characters a name no other session has."""
    name = shortened_name(session_id)
    if len(name) == len(session_id):
        return name
    digest = hashlib.sha256(session_id.encode()).hexdigest()[:10]
    return f"{name[:34].rstrip('-')}-{digest}"


def label_value(value: str) -> str:
    """``value`` within the syntax of a label."""
    cleaned = re.sub(r"[^a-zA-Z0-9_.-]", "-", value).strip("-._")
    return (cleaned or "default")[:63].rstrip("-._")


def annotated_session(resource: Any) -> str:
    """The session id written on the object, or ``""``: one made by an earlier release has none."""
    annotations = getattr(resource.metadata, "annotations", None)
    found = annotations.get(SESSION_ID_ANNOTATION) if isinstance(annotations, dict) else None
    return str(found or "")


def labelled_session(resource: Any) -> str:
    """The object's session label: the id itself, or what is left of it."""
    return str((resource.metadata.labels or {}).get(SESSION_LABEL, ""))


def belongs_to(resource: Any, session_id: str) -> bool:
    if owner := annotated_session(resource):
        return owner == session_id
    return labelled_session(resource) == label_value(session_id)
