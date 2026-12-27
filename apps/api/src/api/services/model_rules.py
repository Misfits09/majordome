"""The organization's rules on providers and models, as the gateway and harness admission
read them: from its ``models`` settings, at each call, so a change applies at once."""

from __future__ import annotations

from typing import Any

from config_engine.cascading import RoutingPolicy

from api.services.audit import ModelDataGovernance
from api.services.settings import effective_settings
from specifications.interfaces.llm import ModelRules, ModelScope


def rules_from_settings(models: Any) -> ModelRules:
    data = ModelDataGovernance.from_settings(
        {key: models.get(key) for key in ("provider_allowlist", "zero_retention", "region")}
    )
    patterns = RoutingPolicy.from_settings(
        {key: models.get(key) for key in ("allowed_models", "forbidden_models")}
    )
    return ModelRules(
        provider_allowlist=data.provider_allowlist,
        allowed_models=patterns.allowed_models,
        forbidden_models=patterns.forbidden_models,
        zero_retention=data.zero_retention,
        region=data.region,
    )


async def model_rules(db_mgr: Any, org_id: str, team_id: str | None = None) -> ModelRules:
    return rules_from_settings(await effective_settings(db_mgr, org_id, "models", team_id=team_id))


class ModelRulesResolver:
    """``ModelRulesResolverProtocol`` over the organization's settings."""

    def __init__(self, db_mgr: Any) -> None:
        self._db = db_mgr

    async def resolve(self, scope: ModelScope) -> ModelRules:
        return await model_rules(self._db, scope.org_id, scope.team_id)
