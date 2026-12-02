"""The models each harness CLI can run, and the organization's say over them.

Aliases resolve to a pinned id before a turn starts, so a vendor moving an alias (``sonnet``)
to a newer model cannot move an agent onto a model the organization has not allowed. The ids
are checked against ``models.allowed_models`` / ``forbidden_models`` under the provider's
prefix (``anthropic/claude-sonnet-5-5``), the same governance every other model call obeys.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from config_engine.cascading import model_is_allowed

from specifications.interfaces.harness import (
    HARNESS_PROVIDERS,
    HarnessSpec,
    HarnessUnavailableError,
)


@dataclass(frozen=True)
class HarnessModel:
    id: str
    aliases: tuple[str, ...] = ()
    title: str = ""
    # The model the CLI uses for its own small chores (titles, command descriptions).
    small: bool = False


CATALOGUE: Mapping[str, tuple[HarnessModel, ...]] = {
    "claude_code": (
        HarnessModel("claude-sonnet-5-5", ("sonnet",), "Claude Sonnet 5.5"),
        HarnessModel("claude-opus-5-5", ("opus",), "Claude Opus 5.5"),
        HarnessModel("claude-fable-5-2", ("fable",), "Claude Fable 5.2"),
        HarnessModel("claude-haiku-5-5", ("haiku",), "Claude Haiku 5.5", small=True),
    ),
    "codex": (
        HarnessModel("gpt-5.5-codex", ("codex",), "GPT-5.5 Codex"),
        HarnessModel("gpt-5.5", (), "GPT-5.5"),
        HarnessModel("gpt-5.5-mini", ("mini",), "GPT-5.5 mini", small=True),
    ),
}


def resolve_alias(kind: str, requested: str) -> str:
    """The pinned id of ``requested`` (an alias or an id); the catalogue's first for none."""
    models = CATALOGUE.get(kind, ())
    wanted = (requested or "").strip()
    if not wanted:
        return models[0].id if models else ""
    for model in models:
        if wanted == model.id or wanted in model.aliases:
            return model.id
    return wanted


def governed_id(kind: str, model_id: str) -> str:
    """The id as the organization's model lists name it (``anthropic/...``)."""
    provider = HARNESS_PROVIDERS.get(kind, "")
    return model_id if "/" in model_id or not provider else f"{provider}/{model_id}"


def shown_model(spec: HarnessSpec) -> str:
    """The model a harness turn is named by in the cockpit (``anthropic/claude-sonnet-5-5``)."""
    return governed_id(spec.kind, resolve_alias(spec.kind, spec.model))


@dataclass(frozen=True)
class ResolvedModels:
    model: str
    allowed: tuple[str, ...]
    small: str


def resolve_models(
    kind: str,
    requested: str,
    *,
    allowed_models: Sequence[str] = (),
    forbidden_models: Sequence[str] = (),
) -> ResolvedModels:
    """The turn's model, every model the CLI may report, and its small model; refused
    (``model_not_allowed``) when the organization does not allow the turn's model."""

    def allowed(model_id: str) -> bool:
        return model_is_allowed(
            governed_id(kind, model_id),
            allowed_models=tuple(allowed_models),
            forbidden_models=tuple(forbidden_models),
        )

    model = resolve_alias(kind, requested)
    if not model or not allowed(model):
        raise HarnessUnavailableError(
            "model_not_allowed",
            f"The model '{model or requested}' is not allowed in this organization; choose another "
            "in the agent's settings.",
        )
    permitted = tuple(m.id for m in CATALOGUE.get(kind, ()) if allowed(m.id))
    if model not in permitted:
        permitted = (model, *permitted)
    small = next((m.id for m in CATALOGUE.get(kind, ()) if m.small and m.id in permitted), model)
    return ResolvedModels(model=model, allowed=permitted, small=small)


def catalogue_for(kind: str) -> list[dict[str, object]]:
    """The models a picker lists for ``kind``."""
    return [
        {"id": m.id, "aliases": list(m.aliases), "title": m.title or m.id, "small": m.small}
        for m in CATALOGUE.get(kind, ())
    ]
