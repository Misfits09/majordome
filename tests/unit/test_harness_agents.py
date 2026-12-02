"""An agent's runtime: validated when it is saved, and carried to the turn's policy."""

from __future__ import annotations

import pytest
from api.models import AgentPersonaModel, HarnessSpecModel
from api.services.personas import PersonaError, get_persona, save_persona
from api.services.settings import save_org_config
from pydantic import ValidationError


def _persona(org: str, **fields: object) -> AgentPersonaModel:
    return AgentPersonaModel(
        id=f"persona-{org}",
        name="Claude",
        role_title="Engineer",
        system_prompt="x",
        scope="org",
        **fields,  # type: ignore[arg-type]
    )


async def test_a_harness_the_organization_blocked_is_refused() -> None:
    await save_org_config(None, "ha_off", "harness", {"blocked_kinds": ["claude_code"]}, [])
    with pytest.raises(PersonaError, match="blocked in this organization"):
        await save_persona(
            None,
            "ha_off",
            "admin",
            True,
            _persona("ha_off", harness=HarnessSpecModel(kind="claude_code")),
        )


async def test_a_harness_needs_a_sandbox() -> None:
    await save_org_config(None, "ha_box", "harness", {}, [])
    persona = _persona(
        "ha_box", harness=HarnessSpecModel(kind="claude_code"), sandbox_enabled=False
    )
    with pytest.raises(PersonaError, match="needs a sandbox"):
        await save_persona(None, "ha_box", "admin", True, persona)


async def test_a_saved_runtime_comes_back_whole() -> None:
    await save_org_config(None, "ha_ok", "harness", {}, [])
    spec = HarnessSpecModel(
        kind="claude_code",
        auth="api_key",
        host="runner_then_sandbox",
        model="opus",
        fallback="native",
    )
    saved = await save_persona(None, "ha_ok", "admin", True, _persona("ha_ok", harness=spec))
    found = await get_persona(None, "ha_ok", "admin", saved.id, enforce_access=False)
    assert found is not None and found.harness == spec


def test_an_invalid_runtime_is_refused_before_saving() -> None:
    with pytest.raises(ValidationError):
        HarnessSpecModel(kind="codex", auth="subscription", host="sandbox")
