"""Organization values that only repeat the default are dropped, and only where that changes
nothing the organization gets."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import pytest
from api.auth.sso_policy import domain_permitted
from api.services.audit import GovernancePolicy, RetentionPolicy
from api.services.memory import MemoryPolicy
from api.services.model_rules import rules_from_settings
from api.services.redaction import RedactionPolicy
from api.services.settings import reset_memory_settings, resolve_settings, save_org_config
from config_engine import CascadingSettingsResolver
from config_engine.cascading import RoutingPolicy
from config_engine.registry import REGISTRY, domains, system_defaults
from config_engine.stored_defaults import repeated_defaults


def _whole_page(domain: str) -> dict[str, Any]:
    """What the old form stored: every value an organization may set, at its default."""
    return {
        key: value
        for key, value in system_defaults(domain).items()
        if REGISTRY[domain][key].policy in ("org", "org_default")
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("domain", sorted(domains()))
async def test_cleaning_changes_no_value_an_organization_gets(
    domain: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    for spec in REGISTRY[domain].values():
        for name in spec.env:
            monkeypatch.delenv(name, raising=False)
    stored = _whole_page(domain)
    removed = repeated_defaults(domain, stored, [])
    reset_memory_settings()
    await save_org_config(None, "o1", domain, stored, [])
    before = await resolve_settings(None, "o1", domain)
    kept = {key: value for key, value in stored.items() if key not in removed}
    await save_org_config(None, "o1", domain, kept, [])
    after = await resolve_settings(None, "o1", domain)

    assert after.effective == before.effective
    # And the organization now follows a later default.
    later = CascadingSettingsResolver({domain: {key: "later" for key in removed}})
    followed = later.resolve(domain, org_config=kept).effective
    assert all(followed[key] == "later" for key in removed)


# Code that reads the stored values itself, with defaults of its own.
_RAW_READERS: dict[str, list[Callable[[dict[str, Any]], object]]] = {
    "governance": [
        GovernancePolicy.from_settings,
        RetentionPolicy.from_settings,
        RedactionPolicy.from_settings,
        lambda config: bool(config.get("auto_resume_turns", True)),
        lambda config: config.get("hooks") or [],
    ],
    "memory": [MemoryPolicy.from_settings],
    "general": [lambda config: domain_permitted("someone@other.example", config)],
    "models": [rules_from_settings, RoutingPolicy.from_settings],
}


@pytest.mark.parametrize("domain", sorted(_RAW_READERS))
def test_what_reads_the_stored_values_reads_the_same_without_them(domain: str) -> None:
    stored = _whole_page(domain)
    removed = repeated_defaults(domain, stored, [])
    assert removed, domain
    kept = {key: value for key, value in stored.items() if key not in removed}
    for read in _RAW_READERS[domain]:
        assert read(kept) == read(stored), read


def test_a_choice_is_never_taken_for_a_copy() -> None:
    general = _whole_page("general")
    # Changed, locked, or where the operator's variable may say otherwise: kept.
    removed = repeated_defaults(
        "general", {**general, "max_turns": general["max_turns"], "unknown": 1}, []
    )
    assert "max_turns" not in removed and "unknown" not in removed
    key = removed[0]
    assert key not in repeated_defaults("general", general, [key])
    assert repeated_defaults("general", {key: "something else"}, []) == []
    # Where who chose it matters, a stored default is a choice.
    models = _whole_page("models")
    assert "default_reasoning_effort" not in repeated_defaults("models", models, [])
