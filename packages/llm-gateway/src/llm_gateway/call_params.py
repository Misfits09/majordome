"""What a given model accepts in a request, and how long it may stay silent."""

from __future__ import annotations

import copy
from typing import Any

import litellm

from llm_gateway.model_facts import facts_for
from specifications.interfaces.llm import ModelRequest

# A provider that sends nothing for this long has stopped answering.
IDLE_SECONDS = 90.0
# Reasoning models may think for minutes before their first word.
REASONING_FIRST_OUTPUT_SECONDS = 600.0
CONNECT_SECONDS = 15.0


def accepts(model: str, **params: Any) -> bool:
    """Whether LiteLLM would send ``params`` to ``model`` (it refuses the whole call otherwise)."""
    try:
        name, provider, _, _ = litellm.get_llm_provider(model)
        litellm.utils.get_optional_params(model=name, custom_llm_provider=provider, **params)
    except litellm.exceptions.UnsupportedParamsError:
        return False
    except Exception:  # an unknown provider: the call itself will say what is wrong
        return True
    return True


def drop_unsupported(kwargs: dict[str, Any]) -> None:
    """Leave out a temperature or a reasoning effort the model does not take."""
    model = str(kwargs.get("model") or "")
    effort = kwargs.get("reasoning_effort")
    if effort is not None and not accepts(model, reasoning_effort=effort):
        kwargs.pop("reasoning_effort")
    if "temperature" in kwargs:
        together = {"temperature": kwargs["temperature"]}
        if "reasoning_effort" in kwargs:
            together["reasoning_effort"] = kwargs["reasoning_effort"]
        if not accepts(model, **together):
            kwargs.pop("temperature")


def reasons(model: str, request: ModelRequest) -> bool:
    if request.thinking_budget_tokens is not None:
        return True
    if request.reasoning_effort == "none":
        return False
    if request.reasoning_effort is not None or ((facts := facts_for(model)) and facts.reasoning):
        return True
    try:
        return bool(litellm.supports_reasoning(model=model))
    except Exception:
        return False


def first_output_seconds(model: str, request: ModelRequest) -> float:
    return REASONING_FIRST_OUTPUT_SECONDS if reasons(model, request) else IDLE_SECONDS


def strict_schema(schema: dict[str, Any]) -> dict[str, Any]:
    """``schema`` as OpenAI's strict mode takes it: every object closed, every field required."""
    strict = copy.deepcopy(schema)
    pending: list[Any] = [strict]
    while pending:
        node = pending.pop()
        if isinstance(node, list):
            pending.extend(node)
            continue
        if not isinstance(node, dict):
            continue
        node.pop("default", None)
        for key, value in node.items():
            # The names under these are the caller's fields, not keywords.
            if key in ("properties", "$defs") and isinstance(value, dict):
                pending.extend(value.values())
            else:
                pending.append(value)
        if node.get("type") == "object" and isinstance(node.get("properties"), dict):
            node["additionalProperties"] = False
            node["required"] = list(node["properties"])
    return strict


def refused_schema(error: Exception) -> bool:
    """Whether the provider refused the request for its output schema."""
    if not isinstance(error, litellm.exceptions.BadRequestError):
        return False
    text = str(error).lower()
    return "response_format" in text or "json_schema" in text or "schema" in text
