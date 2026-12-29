"""The mission an organization has without making one: the deployment's label
(``GITHUB_TRIGGER_LABEL``) on an issue, and comments that address the agent or sit on such an issue.

It is stored like any other the first time an event needs it, so its runs are recorded and shown,
and an administrator can change it or switch it off. It runs as the event's author, and gives way
to the organization's own missions on forge events.
"""

from __future__ import annotations

import hashlib
import os
from dataclasses import replace

from api.services.missions import MissionStore
from specifications.interfaces.automation import (
    Delivery,
    Mission,
    MissionTrigger,
    TriggerFilter,
)

# Also of the built-in missions of sessions started before they were stored.
BUILT_IN_PREFIX = "default_"


def is_built_in(mission: Mission) -> bool:
    return mission.id.startswith(BUILT_IN_PREFIX)


def _triggers(label: str) -> tuple[MissionTrigger, ...]:
    return (
        MissionTrigger("github_issue_label", TriggerFilter(labels=(label,))),
        MissionTrigger("github_issue_comment"),
        MissionTrigger("github_issue_comment", TriggerFilter(labels=(label,))),
    )


def _name(label: str) -> str:
    return f"Issues labelled {label}"[:120]


def built_in_mission(org_id: str) -> Mission:
    label = os.getenv("GITHUB_TRIGGER_LABEL", "ai-fix")
    return Mission(
        id=f"{BUILT_IN_PREFIX}{hashlib.sha256(org_id.encode()).hexdigest()[:16]}",
        org_id=org_id,
        name=_name(label),
        instructions="",
        scope="org",
        triggers=_triggers(label),
        deliveries=(Delivery("session"),),
        # Its work is a pull request for the issue.
        github_write=True,
        follows_deployment=True,
    )


async def ensure_built_in(store: MissionStore, org_id: str) -> Mission:
    """The organization's built-in mission as stored, made at its first use. It follows the
    deployment's label until someone changes its triggers."""
    wanted = built_in_mission(org_id)
    held = await store.create_built_in(wanted)
    if not held.follows_deployment or held.triggers == wanted.triggers:
        return held

    def follow(now: Mission) -> Mission:
        [earlier] = now.triggers[0].filter.labels
        name = wanted.name if now.name == _name(earlier) else now.name
        return replace(now, triggers=wanted.triggers, name=name)

    return await store.follow_deployment(org_id, held.id, follow) or held
