"""Typed settings: schema, member values and organization policy."""

import logging
from typing import Any

from config_engine import REGISTRY, FieldError, validate_locked_keys
from config_engine import validate as validate_setting
from config_engine.registry import instance_values, writable_keys
from fastapi import (
    APIRouter,
    HTTPException,
    Request,
)
from llm_gateway.model_policy import model_refusal

from api.auth.access import _get_request_identity, _require_admin
from api.auth.roles import can_write
from api.models import (
    UpdateOrgSettingsRequest,
    UpdateUserSettingsRequest,
)
from api.services.audit import (
    AuditService,
)
from api.services.default_agent import default_agent_errors
from api.services.model_rules import rules_from_settings
from api.services.settings import (
    audited_changes,
    delete_user_config,
    load_org_config,
    load_user_config,
    merged_config,
    merged_locks,
    resolve_settings,
    save_user_config,
    update_org_config,
)
from api.services.settings_checks import item_errors
from api.turns.shared import _settings_resolver

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/v1", tags=["Sessions & Telemetry"])


def _settings_validation_error(errors: list[FieldError]) -> HTTPException:
    return HTTPException(
        status_code=422,
        detail=[{"key": e.key, "message": e.message} for e in errors],
    )


def _require_known_domain(domain: str) -> None:
    if domain not in REGISTRY:
        raise HTTPException(status_code=404, detail=f"Unknown settings domain '{domain}'")


@router.get("/settings-schema")
async def get_settings_schema(request: Request) -> dict[str, Any]:
    """Every settings domain's fields (type, policy, default, constraints) for form rendering.

    The cockpit builds its organization and member settings forms from this, so a field
    exists in the UI if and only if it is declared in the registry.
    """
    _get_request_identity(request)
    return {
        "domains": {
            domain: [
                {
                    "key": spec.key,
                    "kind": spec.kind,
                    "default": spec.default,
                    "policy": spec.policy,
                    "ceiling": spec.ceiling,
                    "instance_env": list(spec.env),
                    "description": spec.description,
                    "choices": list(spec.choices),
                    "minimum": spec.minimum,
                    "maximum": spec.maximum,
                    "label": spec.label,
                    "unit": spec.unit,
                    "one_per_line": spec.one_per_line,
                    "advanced": spec.advanced,
                    "deprecated": spec.deprecated,
                }
                for spec in specs.values()
            ]
            for domain, specs in REGISTRY.items()
        }
    }


@router.get("/settings/{domain}")
async def get_domain_settings(domain: str, request: Request) -> dict[str, Any]:
    """Retrieve cascading settings for the current user and organization."""
    org_id, user_id, _ = _get_request_identity(request)
    _require_known_domain(domain)
    db_mgr = getattr(request.app.state, "db_manager", None)
    return (await resolve_settings(db_mgr, org_id, domain, user_id)).to_dict()


@router.put("/settings/{domain}")
async def update_user_domain_settings(
    domain: str,
    body: UpdateUserSettingsRequest,
    request: Request,
) -> dict[str, Any]:
    """Save member overrides for a domain; org-managed or locked keys are rejected."""
    org_id, user_id, roles = _get_request_identity(request)
    if not can_write(roles):
        raise HTTPException(
            status_code=403, detail="Forbidden: viewers cannot update user settings"
        )
    _require_known_domain(domain)
    checked = validate_setting(domain, body.overrides, writer="member")
    if not checked.ok:
        raise _settings_validation_error(checked.errors)

    db_mgr = getattr(request.app.state, "db_manager", None)
    current = await load_user_config(db_mgr, org_id, user_id, domain)
    references = await default_agent_errors(
        db_mgr,
        org_id,
        user_id,
        roles,
        domain=domain,
        writer="member",
        values=checked.values,
        stored=current,
    )
    if references:
        raise _settings_validation_error(references)
    _, locked_keys = await load_org_config(db_mgr, org_id, domain)
    allowed, rejected = _settings_resolver.filter_valid_user_overrides(
        domain, checked.values, locked_keys
    )
    current.update(allowed)
    await save_user_config(db_mgr, org_id, user_id, domain, current)
    await AuditService(db_mgr).record(
        "settings_change",
        org_id=org_id,
        actor_user_id=user_id,
        result_summary=f"updated user settings domain '{domain}'",
        metadata={"domain": domain, "keys": sorted(allowed.keys())},
    )

    res = (await resolve_settings(db_mgr, org_id, domain, user_id)).to_dict()
    if rejected:
        res["warning"] = f"Locked keys ignored by organization policy: {rejected}"
    return res


@router.delete("/settings/{domain}")
async def reset_user_domain_settings(domain: str, request: Request) -> dict[str, Any]:
    """Reset member overrides for a domain back to organization defaults."""
    org_id, user_id, roles = _get_request_identity(request)
    if not can_write(roles):
        raise HTTPException(status_code=403, detail="Forbidden: viewers cannot reset settings")
    _require_known_domain(domain)
    db_mgr = getattr(request.app.state, "db_manager", None)
    await delete_user_config(db_mgr, org_id, user_id, domain)
    return (await resolve_settings(db_mgr, org_id, domain, None)).to_dict()


@router.delete("/settings/{domain}/{key}")
async def reset_user_setting(domain: str, key: str, request: Request) -> dict[str, Any]:
    """Remove one personal override: the setting follows the organization's value again,
    including its later changes."""
    org_id, user_id, roles = _get_request_identity(request)
    if not can_write(roles):
        raise HTTPException(status_code=403, detail="Forbidden: viewers cannot reset settings")
    _require_known_domain(domain)
    db_mgr = getattr(request.app.state, "db_manager", None)
    current = await load_user_config(db_mgr, org_id, user_id, domain)
    if current.pop(key, None) is not None:
        await save_user_config(db_mgr, org_id, user_id, domain, current)
    return (await resolve_settings(db_mgr, org_id, domain, user_id)).to_dict()


@router.get("/admin/settings/{domain}")
async def get_org_admin_settings(domain: str, request: Request) -> dict[str, Any]:
    """The organization's values, locks and where each value comes from (admin only).

    ``provenance`` says, per key, whether the value is the platform default, the operator's
    (``instance``: an environment variable, read-only here) or the organization's own.
    """
    org_id, _, _ = _require_admin(request)
    _require_known_domain(domain)
    db_mgr = getattr(request.app.state, "db_manager", None)
    _, locked_keys = await load_org_config(db_mgr, org_id, domain)
    resolved = await resolve_settings(db_mgr, org_id, domain)
    org_keys = writable_keys(domain, "org")
    system_defaults = {
        k: v for k, v in _settings_resolver.get_system_defaults(domain).items() if k in org_keys
    }
    return {
        "domain": domain,
        "config": {k: v for k, v in resolved.effective.items() if k in org_keys},
        "locked_keys": locked_keys,
        "system_defaults": system_defaults,
        "instance": instance_values(domain),
        "provenance": {k: v.to_dict() for k, v in resolved.provenance.items()},
    }


@router.put("/admin/settings/{domain}")
async def update_org_admin_settings(
    domain: str,
    body: UpdateOrgSettingsRequest,
    request: Request,
) -> dict[str, Any]:
    """Save the organization's defaults and locked keys for a domain (admin only).

    Without ``base_config`` the body replaces what is stored. With it (the values the caller was
    shown for the keys it changes), only those keys change: a key in ``base_config`` and not in
    ``config`` is removed and follows the default again.
    """
    org_id, admin_user, roles = _require_admin(request)
    _require_known_domain(domain)
    checked = validate_setting(domain, body.config, writer="org")
    db_mgr = getattr(request.app.state, "db_manager", None)
    stored, _ = await load_org_config(db_mgr, org_id, domain)
    base = None
    if body.base_config is not None:
        # A key of the base that the config leaves out goes back to the default, even when its
        # stored value would no longer pass validation.
        validated = validate_setting(domain, body.base_config, writer="org").values
        base = {**body.base_config, **validated}
    references = await default_agent_errors(
        db_mgr,
        org_id,
        admin_user,
        roles,
        domain=domain,
        writer="org",
        values=checked.values,
        stored=stored,
    )
    items = item_errors(
        domain, checked.values, stored, getattr(request.app.state, "sandbox_driver", None)
    )
    errors = [
        *checked.errors,
        *validate_locked_keys(domain, body.locked_keys),
        *references,
        *items,
    ]
    if errors:
        raise _settings_validation_error(errors)

    def change(config: dict[str, Any], locked: list[str]) -> tuple[dict[str, Any], list[str]]:
        if base is None:
            return checked.values, body.locked_keys
        return (
            merged_config(config, checked.values, base),
            merged_locks(locked, body.locked_keys, body.base_locked_keys or []),
        )

    if domain == "models":
        shown, locked = await load_org_config(db_mgr, org_id, domain)
        _refuse_excluded_models(shown, change(dict(shown), locked)[0])
    before, after, locked_keys = await update_org_config(db_mgr, org_id, domain, change)
    # "Who changed what policy, when", with the values.
    await AuditService(db_mgr).record(
        "settings_change",
        org_id=org_id,
        actor_user_id=admin_user,
        result_summary=f"updated org settings domain '{domain}'",
        metadata={
            "domain": domain,
            "keys": sorted(checked.values.keys()),
            "changes": audited_changes(domain, before, after),
        },
    )
    return {"status": "ok", "domain": domain, "config": after, "locked_keys": locked_keys}


def _refuse_excluded_models(stored: dict[str, Any], config: dict[str, Any]) -> None:
    """A fast or fail-over model the organization's own rules exclude is refused at the save,
    not at the first call that needs it."""
    rules = rules_from_settings(config)
    errors = [
        FieldError(key, reason)
        for key in ("default_model", "fast_model", "economy_model", "fallback_models")
        if config.get(key) != stored.get(key)
        for model in _as_names(config.get(key))
        if (reason := model_refusal(model, rules))
    ]
    if errors:
        raise _settings_validation_error(errors)


def _as_names(value: Any) -> list[str]:
    names = value.split(",") if isinstance(value, str) else value or []
    return [str(name).strip() for name in names if str(name).strip()]
