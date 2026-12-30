"""Organization values that only repeat the platform default.

The settings forms once stored every value they showed, so an organization that changed one field
kept a copy of each other default of that page and stopped following later ones. Such a copy is
removed only where that changes nothing the organization gets today.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from typing import Any

from .registry import SettingSpec, specs_for

# Read where it matters who chose the value: a stored default counts as a choice there.
_SOURCE_MATTERS = frozenset({("models", "default_reasoning_effort")})

# Migration ``110_stored_defaults`` uses this module before ``113_retired_setting_keys`` moves
# the values of retired keys: a stored default of the key that replaced one hides the old value.
_REPLACES_A_KEY = frozenset(
    ("models", key)
    for key in (
        "routing_mode",
        "fast_model",
        "economy_model",
        "provider_allowlist",
        "zero_retention",
        "region",
        "member_keys",
    )
) | {("github", "publish_as"), ("github", "signing")}


def _same(stored: Any, default: Any) -> bool:
    """Equal and of the same type: ``True`` is not ``1``, and an unsure match is kept."""
    return json.dumps(stored, sort_keys=True) == json.dumps(default, sort_keys=True)


def _removable(domain: str, spec: SettingSpec) -> bool:
    return (
        spec.policy in ("org", "org_default")
        # The operator's variable may differ from the default, and whoever cleans may not see it.
        and not spec.env
        and (domain, spec.key) not in _SOURCE_MATTERS
        and (domain, spec.key) not in _REPLACES_A_KEY
    )


def repeated_defaults(domain: str, config: Mapping[str, Any], locked: Sequence[str]) -> list[str]:
    """The keys of an organization's stored ``config`` that can go. A locked key stays: the
    lock is a decision about that value."""
    specs = specs_for(domain)
    return [
        key
        for key, value in config.items()
        if key not in locked
        and (spec := specs.get(key)) is not None
        and _removable(domain, spec)
        and _same(value, spec.default)
    ]
