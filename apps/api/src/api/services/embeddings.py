"""Embeddings through the gateway: the organization's keys, limits, data rules and ledger apply,
as they do to a chat call."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

from llm_gateway.gateway import LiteLLMGateway, NoEmbeddingProvider

from specifications.interfaces.llm import ModelScope, current_model_scope

_gateway: LiteLLMGateway | None = None


class EmbeddingError(RuntimeError):
    """The configured provider could not be used: refused by a rule or a limit, or failing."""


def bind_embeddings(gateway: Any) -> None:
    """The gateway embeddings go through; the deterministic stub has none, so they stay local."""
    global _gateway
    _gateway = gateway if isinstance(gateway, LiteLLMGateway) else None


@contextmanager
def organization_scope(org_id: str, user_id: str | None = None) -> Iterator[None]:
    """Name the organization embeddings are made for, unless a turn of it already does."""
    current = current_model_scope.get()
    if current is not None and current.org_id == org_id:
        yield
        return
    token = current_model_scope.set(
        ModelScope(org_id=org_id, user_id=user_id or "", call_role="embedding")
    )
    try:
        yield
    finally:
        current_model_scope.reset(token)


async def provider_embedding(text: str, model: str) -> list[float] | None:
    """The vector from ``model``; ``None`` when no provider is configured, or when nothing
    names the organization (its rules could not be applied, so nothing is sent)."""
    if _gateway is None or not model or current_model_scope.get() is None:
        return None
    try:
        [vector] = await _gateway.embed(model, [text])
    except NoEmbeddingProvider:
        return None
    except Exception as err:
        raise EmbeddingError(f"The embedding model '{model}' could not be used: {err}") from err
    return vector
