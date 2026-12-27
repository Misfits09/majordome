"""Whether the organization's rules allow a model, decided in one place.

Every gateway call, embeddings included, and the admission of an external harness turn ask
``model_refusal``: a provider or model the rules exclude is never reached, whoever named it.
"""

from __future__ import annotations

import litellm
from config_engine.cascading import model_is_allowed

from llm_gateway.errors import DataGovernanceError
from specifications.interfaces.llm import ModelRules

# Self-hosted providers keep nothing and run where the organization put them.
SELF_HOSTED_PROVIDERS = frozenset({"ollama", "ollama_chat", "hosted_vllm", "vllm", "lm_studio"})
ZERO_RETENTION_PROVIDERS = frozenset({"openrouter"}) | SELF_HOSTED_PROVIDERS
# Providers whose request names the region. Google AI Studio (``gemini/``) has one global address.
REGION_PROVIDERS = (
    frozenset({"vertex_ai", "bedrock", "bedrock_converse", "aws"}) | SELF_HOSTED_PROVIDERS
)


def provider_of(model: str) -> str:
    """The provider a model id is sent to (``openrouter/anthropic/x`` -> ``openrouter``)."""
    name = (model or "").strip().lower()
    if "/" in name:
        return name.split("/", 1)[0]
    try:
        return str(litellm.get_llm_provider(name)[1])
    except Exception:
        return name


def _listed(model: str, allowlist: tuple[str, ...]) -> bool:
    name, provider = model.lower(), provider_of(model)
    wanted = [entry.strip().lower().rstrip("/") for entry in allowlist]
    return any(
        entry in (provider, name) or name.startswith(f"{entry}/") for entry in wanted if entry
    )


def model_refusal(model: str, rules: ModelRules, *, chat: bool = True) -> str | None:
    """Why ``model`` may not be called under ``rules``, or ``None``. The allowed and forbidden
    patterns name chat models: an embedding call (``chat=False``) obeys the other rules."""
    name = (model or "").strip()
    provider = provider_of(name)
    if rules.provider_allowlist and not _listed(name, rules.provider_allowlist):
        return (
            f"Model provider '{provider}' is not permitted by the organization's data rules "
            f"('{name}' was not called)."
        )
    # With no pattern there is nothing to judge a name by: the provider says if it is unknown.
    patterns = rules.allowed_models or rules.forbidden_models
    if (
        chat
        and patterns
        and not model_is_allowed(
            name, allowed_models=rules.allowed_models, forbidden_models=rules.forbidden_models
        )
    ):
        return f"The model '{name}' is not allowed by the organization's model policy."
    if rules.zero_retention and provider not in ZERO_RETENTION_PROVIDERS:
        return (
            f"Zero retention is required, but it cannot be requested from '{provider}'. "
            "Use an OpenRouter or self-hosted model, or turn the setting off "
            "(Settings > Governance)."
        )
    if rules.region and provider not in REGION_PROVIDERS:
        return (
            f"A region ('{rules.region}') is required, but it cannot be requested from "
            f"'{provider}'. Use a self-hosted model, or clear the setting (Settings > Governance)."
        )
    return None


def require_allowed(model: str, rules: ModelRules, *, chat: bool = True) -> None:
    if reason := model_refusal(model, rules, chat=chat):
        raise DataGovernanceError(reason)
