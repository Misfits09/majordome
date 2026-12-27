"""What the platform knows about the models it picks by default, when nothing better is known.

LiteLLM's model table (``litellm.model_cost``) and the providers' live listings are read first;
this table covers the models ``config_engine.model_defaults`` chooses, so a default the table
of the installed LiteLLM does not list is still priced and sized. Prices are USD per million
tokens; ``tests/unit/test_model_table.py`` fails when the two tables differ by more than 10%.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class ModelFacts:
    context_window: int
    max_output_tokens: int
    input_usd: float
    output_usd: float
    cache_read_usd: float
    cache_write_usd: float
    reasoning: bool = True


def _anthropic(input_usd: float, output_usd: float, cache_read_usd: float) -> ModelFacts:
    # Anthropic bills 5-minute cache writes at 1.25x the input price.
    return ModelFacts(1_000_000, 64_000, input_usd, output_usd, cache_read_usd, input_usd * 1.25)


def _cached(
    window: int, output: int, input_usd: float, output_usd: float, cache_read_usd: float
) -> ModelFacts:
    return ModelFacts(window, output, input_usd, output_usd, cache_read_usd, input_usd)


# Keys are the model's own name, lower-case, with dots written as dashes (``normalised_name``).
# Windows and prices are those of the table shipped with LiteLLM, where it lists the model.
_FACTS: dict[str, ModelFacts] = {
    "claude-opus-5-5": _anthropic(4.0, 20.0, 0.2),
    "claude-sonnet-5-5": _anthropic(2.0, 10.0, 0.1),
    "claude-haiku-5-5": _anthropic(0.1, 0.5, 0.01),
    "gpt-6-astra": _cached(922_000, 128_000, 10.0, 50.0, 1.0),
    "gpt-6-1-sol": _cached(922_000, 128_000, 2.0, 10.0, 0.1),
    "gpt-6-luna": _cached(922_000, 128_000, 0.1, 0.5, 0.01),
    "gemini-4-argon": _cached(1_048_576, 65_536, 4.0, 20.0, 0.2),
    "gemini-3-8-flash": _cached(1_048_576, 65_536, 0.75, 3.75, 0.075),
    "gemini-3-5-flash-lite": _cached(1_048_576, 65_536, 0.3, 2.5, 0.03),
    "deepseek-v4-pro": _cached(1_000_000, 64_000, 1.32, 3.96, 0.044),
    "deepseek-v4-flash": _cached(1_000_000, 64_000, 0.3, 1.2, 0.006),
    "deepseek-v4-1-flash": _cached(1_048_576, 64_000, 0.14, 0.28, 0.014),
}

# A model the table does not name is priced by its family, most specific first.
_FAMILY_PRICES: tuple[tuple[str, tuple[float, float, float, float]], ...] = (
    # System One decision models bill input tokens only.
    ("jev-", (0.042, 0.0, 0.042, 0.042)),
    ("claude-opus", (5.0, 25.0, 0.5, 6.25)),
    ("claude-haiku", (1.0, 5.0, 0.1, 1.25)),
    ("claude", (3.0, 15.0, 0.3, 3.75)),
    ("gpt-4o-mini", (0.15, 0.6, 0.075, 0.15)),
    ("gpt-4o", (2.5, 10.0, 1.25, 2.5)),
    ("deepseek", (0.14, 0.28, 0.014, 0.14)),
    ("flash-lite", (0.1, 0.4, 0.025, 0.1)),
    ("gemini", (0.3, 2.5, 0.03, 0.3)),
)
# Unknown models are never accounted as free.
UNKNOWN_PRICES = (1.0, 3.0, 0.5, 1.0)


def normalised_name(model: str) -> str:
    """``openrouter/anthropic/claude-sonnet-5.5:nitro`` -> ``claude-sonnet-5-5``."""
    name = (model or "").strip().lower().rsplit("/", 1)[-1].split(":", 1)[0]
    return name.replace(".", "-")


def table_names(model: str) -> list[str]:
    """The names LiteLLM's table may list ``model`` under: as given, then, for an OpenRouter
    model, its maker's own name (Claude versions written with dashes there)."""
    if not (model or "").lower().startswith("openrouter/"):
        return [model]
    direct = model.split("/", 1)[1].split(":", 1)[0]
    vendor, _, name = direct.partition("/")
    if vendor == "anthropic":
        return [model, f"anthropic/{name.replace('.', '-')}"]
    if vendor == "google":
        return [model, f"gemini/{name}"]
    return [model, direct]


def facts_for(model: str) -> ModelFacts | None:
    return _FACTS.get(normalised_name(model))


def prices_for(model: str) -> tuple[float, float, float, float]:
    """(input, output, cache read, cache write) USD per million tokens."""
    if facts := facts_for(model):
        return facts.input_usd, facts.output_usd, facts.cache_read_usd, facts.cache_write_usd
    name = normalised_name(model)
    return next((prices for family, prices in _FAMILY_PRICES if family in name), UNKNOWN_PRICES)
