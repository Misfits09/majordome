"""Model work a person asks for between turns, billed and governed like a turn."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from agent_core.model_scope import turn_model_scope
from llm_gateway.model_policy import require_allowed

from api.services.model_rules import model_rules
from api.turns.runner import _chosen_agent, _selection
from api.turns.shared import _turn_service, platform_default_model
from specifications.interfaces.agent import GenerationParams
from specifications.interfaces.llm import current_model_scope
from specifications.interfaces.session import SessionRecord


@asynccontextmanager
async def session_model(
    db_mgr: Any, orchestrator: Any, session: SessionRecord, requester: str, *, call_role: str
) -> AsyncIterator[tuple[str, GenerationParams]]:
    """The model the session's next turn would use and its settings, with its keys, limits and
    data rules bound.

    Raises ``DataGovernanceError`` when the organization's rules exclude that model.
    """
    metadata = session.metadata if isinstance(session.metadata, dict) else {}
    binding = await _turn_service.plan_turn(
        db_mgr=db_mgr,
        org_id=session.tenant_org_id,
        user_id=session.tenant_user_id,
        agent_id=_chosen_agent(_selection(None, metadata), metadata, None),
        request_model=None,
        reasoning_effort=None,
        enabled_toolsets=frozenset(),
        global_default_model=platform_default_model(orchestrator),
        session_permission_mode=metadata.get("permission_mode"),
        requester_user_id=requester,
        turn_id=None,
    )
    model = binding.model or platform_default_model(orchestrator)
    attribution = binding.policy.attribution
    require_allowed(model, await model_rules(db_mgr, session.tenant_org_id, attribution.team_id))
    token = current_model_scope.set(
        turn_model_scope(
            session.tenant_org_id,
            session.tenant_user_id,
            session.session_id,
            binding.policy,
            call_role=call_role,
        )
    )
    try:
        yield model, binding.policy.generation
    finally:
        current_model_scope.reset(token)
