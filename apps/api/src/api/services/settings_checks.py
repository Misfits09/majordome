"""Checks of a setting's items that the registry cannot make: what the platform would do with
them, refused at the save instead of being ignored later without a word."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from config_engine import FieldError
from sandbox_driver.egress import entry_error

from api.services.redaction_patterns import pattern_error


def item_errors(
    domain: str, values: Mapping[str, Any], stored: Mapping[str, Any], driver: object
) -> list[FieldError]:
    """The items of ``values`` that would do nothing. One already stored is left alone, so that
    an older list can still be edited."""
    if domain != "governance":
        return []

    def egress(entry: str) -> str | None:
        return entry_error(entry, host_patterns=getattr(driver, "supports_host_patterns", True))

    return [
        FieldError(key, reason)
        for key, check in (("egress_allowlist", egress), ("redaction_patterns", pattern_error))
        for item in values.get(key) or ()
        if item not in (stored.get(key) or ()) and (reason := check(item))
    ]
