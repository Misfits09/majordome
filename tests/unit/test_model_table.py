"""The model table a release ships with: chosen over a download, and the platform's agrees."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from config_engine.model_defaults import PROVIDER_TIERS
from litellm.litellm_core_utils.get_model_cost_map import GetModelCostMap
from llm_gateway.model_facts import facts_for, table_names

TIER_MODELS = sorted({m for tiers in PROVIDER_TIERS.values() for m in tiers.models()})


def _shipped() -> dict[str, Any]:
    return dict(GetModelCostMap.load_local_model_cost_map())


def _entry(model: str) -> dict[str, Any] | None:
    table = _shipped()
    for name in table_names(model):
        # The table lists a maker's own models with or without the maker's prefix.
        for key in (name, name.removeprefix("anthropic/").removeprefix("openai/")):
            if key in table:
                return table[key]
    return None


@pytest.mark.parametrize("model", [m for m in TIER_MODELS if not m.startswith("openrouter/")])
def test_every_default_model_is_in_the_shipped_table(model: str) -> None:
    assert _entry(model) is not None, f"{model} is unknown to the pinned LiteLLM"


@pytest.mark.parametrize("model", TIER_MODELS)
def test_the_platforms_own_figures_agree_with_the_shipped_table(model: str) -> None:
    entry, facts = _entry(model), facts_for(model)
    if entry is None:
        return  # only the platform knows it
    assert facts is not None
    for ours, theirs in (
        (facts.context_window, entry["max_input_tokens"]),
        (facts.input_usd, entry["input_cost_per_token"] * 1_000_000),
        (facts.output_usd, entry["output_cost_per_token"] * 1_000_000),
    ):
        assert ours == pytest.approx(theirs, rel=0.1)


@pytest.mark.parametrize(("chosen", "forced"), [(None, "True"), ("False", "False")])
def test_the_platform_starts_on_the_shipped_table_unless_told_to_download(
    chosen: str | None, forced: str
) -> None:
    env = {k: v for k, v in os.environ.items() if k != "LITELLM_LOCAL_MODEL_COST_MAP"}
    if chosen is not None:
        env["LITELLM_LOCAL_MODEL_COST_MAP"] = chosen
        # The download it asks for fails at once, and LiteLLM falls back to its copy.
        env["LITELLM_MODEL_COST_MAP_URL"] = "http://127.0.0.1:1/table.json"
    script = (
        "import api, litellm, os;"
        "from litellm.litellm_core_utils.get_model_cost_map import get_model_cost_map_source_info;"
        "print(os.environ['LITELLM_LOCAL_MODEL_COST_MAP'],"
        " get_model_cost_map_source_info()['is_env_forced'])"
    )
    env["PYTHONPATH"] = os.pathsep.join([*sys.path])
    out = subprocess.run(
        [sys.executable, "-c", script],
        env=env,
        cwd=Path(__file__).parents[2],
        capture_output=True,
        text=True,
        check=True,
        timeout=120,
    ).stdout.split()
    assert out[-2:] == [forced, "True" if forced == "True" else "False"]
