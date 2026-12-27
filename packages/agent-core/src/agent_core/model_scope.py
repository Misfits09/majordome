"""Who a session's model calls are made for, from the policy its turn resolved."""

from __future__ import annotations

from specifications.interfaces.agent import TurnPolicy
from specifications.interfaces.llm import ModelScope


def turn_model_scope(
    org_id: str,
    user_id: str,
    session_id: str,
    policy: TurnPolicy,
    *,
    call_role: str,
    zero_retention: bool = False,
    region: str = "",
) -> ModelScope:
    attribution = policy.attribution
    return ModelScope(
        org_id=org_id,
        user_id=user_id,
        session_id=session_id,
        zero_retention=zero_retention,
        region=region,
        provider_preferences=policy.generation.provider_preferences,
        prompt_cache_duration=policy.generation.prompt_cache_duration,
        requester_user_id=attribution.requester_user_id,
        agent_id=attribution.agent_id,
        credential_bindings=attribution.credential_bindings,
        strict_binding=attribution.strict_binding,
        team_id=attribution.team_id,
        turn_id=attribution.turn_id,
        call_role=call_role,
    )
