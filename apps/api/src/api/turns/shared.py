"""Process-wide collaborators of the turn engine."""

import asyncio
import logging
import os
from typing import Any

from config_engine import CascadingSettingsResolver
from fastapi import HTTPException
from pydantic import BaseModel, Field

from api.bootstrap.runtime import default_model
from api.services.audit import (
    GovernanceRateLimiter,
)
from api.services.metrics import record_quota_rejection
from api.services.turn_service import TurnService
from api.turns.routing import (
    _resolve_turn_routing,
    resolve_agent_persona,
)

logger = logging.getLogger(__name__)


_background_tasks: set[asyncio.Task[Any]] = set()

_settings_resolver = CascadingSettingsResolver()


def _api_rate_limit_setting(name: str, default: int) -> int:
    raw = os.getenv(name, "").strip()
    return int(raw) if raw.isdigit() and int(raw) >= 1 else default


# Authenticated-path rate limits: the Slack bot is bounded per
# workspace and per (team, user); the API turn path needs the same ceiling. The buckets
# are process-wide and bounded, matching the shipped replicas: 1 topology.
_api_rate_limiter = GovernanceRateLimiter(
    per_user_per_minute=_api_rate_limit_setting("MAJORDOME_API_RATE_LIMIT_PER_USER", 60),
    per_org_per_minute=_api_rate_limit_setting("MAJORDOME_API_RATE_LIMIT_PER_ORG", 300),
)


def admit_turn(org_id: str, user_id: str) -> None:
    """Count a turn a person asks for against their rate and their organization's: 429 past it.

    Every way to ask for one goes through here (the REST route, the socket, a session opened
    with a prompt, a template). The buckets are this replica's."""
    decision, scope = _api_rate_limiter.check(org_id=org_id, user_id=user_id)
    if decision.allowed:
        return
    record_quota_rejection(scope or "api_user")
    raise HTTPException(
        status_code=429,
        detail="Rate limit exceeded for this "
        f"{'organization' if scope == 'api_org' else 'user'}; retry shortly.",
        headers={"Retry-After": str(decision.retry_after_seconds)},
    )


class FollowUpSuggestion(BaseModel):
    """Validated shape of the auxiliary "what next?" suggestion."""

    suggestion: str = Field(
        default="", description="The person's likely next message; empty when none is clear"
    )


# Shared turn plan/invocation service: both the web handler above and the Slack
# assistant use this, so agent/model/turn/toolset resolution cannot drift between them.
_turn_service = TurnService(
    resolve_agent=resolve_agent_persona,
    resolve_routing=_resolve_turn_routing,
)


def platform_default_model(orchestrator: Any) -> str:
    """The orchestrator's default model, else the deployment's (from its provider keys)."""
    return str(getattr(orchestrator, "default_model", "") or "") or default_model()
