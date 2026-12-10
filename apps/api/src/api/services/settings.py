"""Settings persistence: the one loader for organization, team and member settings.

Reads and writes go to PostgreSQL under the tenant's RLS context. Only a deployment without
a database (local development, e2e) uses the process-local store, and that is decided by the
presence of the database - never as a silent fallback for a database error. A failing read
or write raises: serving defaults for a governance policy because the database hiccuped
would be a quiet policy bypass, and reporting a save as successful when it was not is worse.
"""

from __future__ import annotations

import logging
import os
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from typing import Any

from config_engine import CascadingSettingsResolver, Preset, Resolved, ResolvedSettings
from config_engine.registry import legacy_keys_for, specs_for, writable_keys
from sqlalchemy import select

from api.db.models import OrgSettingModel, TeamSettingModel, UserSettingModel

logger = logging.getLogger(__name__)

_resolver = CascadingSettingsResolver()

# Used only when no database is configured.
_memory_org: dict[tuple[str, str], tuple[dict[str, Any], list[str]]] = {}
_memory_user: dict[tuple[str, str, str], dict[str, Any]] = {}
_memory_team: dict[tuple[str, str, str], dict[str, Any]] = {}


def _has_database(db_mgr: Any) -> bool:
    return db_mgr is not None and getattr(db_mgr, "session_factory", None) is not None


def reset_memory_settings() -> None:
    """Forget the process-local settings (tests)."""
    _memory_org.clear()
    _memory_user.clear()
    _memory_team.clear()


async def load_org_config(
    db_mgr: Any, org_id: str, domain: str
) -> tuple[dict[str, Any], list[str]]:
    """The organization's stored config and locked keys for ``domain``."""
    if not _has_database(db_mgr):
        config, locked = _memory_org.get((org_id, domain), ({}, []))
        return dict(config), list(locked)
    async with db_mgr.session(tenant_org_id=org_id) as session:
        record = (
            await session.execute(
                select(OrgSettingModel).where(
                    OrgSettingModel.org_id == org_id, OrgSettingModel.domain == domain
                )
            )
        ).scalar_one_or_none()
        if record is None:
            return {}, []
        return dict(record.config or {}), list(record.locked_keys or [])


async def save_org_config(
    db_mgr: Any, org_id: str, domain: str, config: dict[str, Any], locked_keys: list[str]
) -> None:
    if not _has_database(db_mgr):
        _memory_org[(org_id, domain)] = (dict(config), list(locked_keys))
        return
    now = int(time.time())
    async with db_mgr.session(tenant_org_id=org_id) as session:
        record = (
            await session.execute(
                select(OrgSettingModel).where(
                    OrgSettingModel.org_id == org_id, OrgSettingModel.domain == domain
                )
            )
        ).scalar_one_or_none()
        if record is None:
            session.add(
                OrgSettingModel(
                    id=f"org_cfg_{uuid.uuid4().hex[:12]}",
                    org_id=org_id,
                    domain=domain,
                    config=config,
                    locked_keys=locked_keys,
                    created_at=now,
                    updated_at=now,
                )
            )
        else:
            record.config = config
            record.locked_keys = locked_keys
            record.updated_at = now


async def load_team_config(db_mgr: Any, org_id: str, team_id: str, domain: str) -> dict[str, Any]:
    """The team's stored defaults for ``domain``."""
    if not _has_database(db_mgr):
        return dict(_memory_team.get((org_id, team_id, domain), {}))
    async with db_mgr.session(tenant_org_id=org_id) as session:
        record = (
            await session.execute(
                select(TeamSettingModel).where(
                    TeamSettingModel.org_id == org_id,
                    TeamSettingModel.team_id == team_id,
                    TeamSettingModel.domain == domain,
                )
            )
        ).scalar_one_or_none()
        return dict(record.config or {}) if record is not None else {}


async def save_team_config(
    db_mgr: Any, org_id: str, team_id: str, domain: str, config: dict[str, Any]
) -> None:
    if not _has_database(db_mgr):
        _memory_team[(org_id, team_id, domain)] = dict(config)
        return
    now = int(time.time())
    async with db_mgr.session(tenant_org_id=org_id) as session:
        record = (
            await session.execute(
                select(TeamSettingModel).where(
                    TeamSettingModel.org_id == org_id,
                    TeamSettingModel.team_id == team_id,
                    TeamSettingModel.domain == domain,
                )
            )
        ).scalar_one_or_none()
        if record is None:
            session.add(
                TeamSettingModel(
                    id=f"team_cfg_{uuid.uuid4().hex[:12]}",
                    org_id=org_id,
                    team_id=team_id,
                    domain=domain,
                    config=config,
                    updated_at=now,
                )
            )
        else:
            record.config = config
            record.updated_at = now


async def load_user_config(db_mgr: Any, org_id: str, user_id: str, domain: str) -> dict[str, Any]:
    """The member's stored overrides for ``domain``."""
    if not _has_database(db_mgr):
        return dict(_memory_user.get((org_id, user_id, domain), {}))
    async with db_mgr.session(tenant_org_id=org_id) as session:
        record = (
            await session.execute(
                select(UserSettingModel).where(
                    UserSettingModel.user_id == user_id,
                    UserSettingModel.org_id == org_id,
                    UserSettingModel.domain == domain,
                )
            )
        ).scalar_one_or_none()
        return dict(record.overrides or {}) if record is not None else {}


async def save_user_config(
    db_mgr: Any, org_id: str, user_id: str, domain: str, overrides: dict[str, Any]
) -> None:
    if not _has_database(db_mgr):
        _memory_user[(org_id, user_id, domain)] = dict(overrides)
        return
    now = int(time.time())
    async with db_mgr.session(tenant_org_id=org_id) as session:
        record = (
            await session.execute(
                select(UserSettingModel).where(
                    UserSettingModel.user_id == user_id,
                    UserSettingModel.org_id == org_id,
                    UserSettingModel.domain == domain,
                )
            )
        ).scalar_one_or_none()
        if record is None:
            session.add(
                UserSettingModel(
                    id=f"user_cfg_{uuid.uuid4().hex[:12]}",
                    user_id=user_id,
                    org_id=org_id,
                    domain=domain,
                    overrides=overrides,
                    created_at=now,
                    updated_at=now,
                )
            )
        else:
            record.overrides = overrides
            record.updated_at = now


async def delete_user_config(db_mgr: Any, org_id: str, user_id: str, domain: str) -> None:
    if not _has_database(db_mgr):
        _memory_user.pop((org_id, user_id, domain), None)
        return
    async with db_mgr.session(tenant_org_id=org_id) as session:
        record = (
            await session.execute(
                select(UserSettingModel).where(
                    UserSettingModel.user_id == user_id,
                    UserSettingModel.org_id == org_id,
                    UserSettingModel.domain == domain,
                )
            )
        ).scalar_one_or_none()
        if record is not None:
            await session.delete(record)


_reported_legacy: set[tuple[str, str, str]] = set()


async def _with_legacy_keys(
    db_mgr: Any, org_id: str, domain: str, config: dict[str, Any]
) -> dict[str, Any]:
    """``config`` plus the values of keys a release merged into ``domain``, from rows not migrated.

    The migration moves them; this read covers a row it could not reach (and the in-memory
    store) for one release. The new key wins when both are set. Every use is logged once.
    """
    merged = dict(config)
    for legacy in legacy_keys_for(domain):
        if legacy.new_key in merged:
            continue
        stored = (
            config
            if legacy.domain == domain
            else (await load_org_config(db_mgr, org_id, legacy.domain))[0]
        )
        if legacy.key not in stored:
            continue
        merged[legacy.new_key] = legacy.translate(stored[legacy.key])
        marker = (org_id, legacy.domain, legacy.key)
        if marker not in _reported_legacy:
            _reported_legacy.add(marker)
            logger.warning(
                "Organization %s still stores %s.%s; read as %s.%s until it is saved again",
                org_id,
                legacy.domain,
                legacy.key,
                legacy.new_domain,
                legacy.new_key,
            )
    return merged


async def resolve_settings(
    db_mgr: Any,
    org_id: str,
    domain: str,
    user_id: str | None = None,
    presets: Sequence[Preset] = (),
    team_id: str | None = None,
    accept: Mapping[str, Callable[[Any], bool]] | None = None,
) -> ResolvedSettings:
    """Each key by its policy: platform -> instance -> organization -> team (in a team's
    context) -> member -> presets; a candidate ``accept`` refuses for its key is skipped."""
    org_config, locked = await load_org_config(db_mgr, org_id, domain)
    team_config = await load_team_config(db_mgr, org_id, team_id, domain) if team_id else {}
    org_config = await _with_legacy_keys(db_mgr, org_id, domain, org_config)
    overrides = await load_user_config(db_mgr, org_id, user_id, domain) if user_id else {}
    # Keys retired from the registry may linger in old rows; they must not resurface.
    # Nor does a value stored under a policy the key no longer has (a member-only key set as an
    # organization default before it became member-only).
    org_keys, member_keys = writable_keys(domain, "org"), writable_keys(domain, "member")
    org_config = {k: v for k, v in org_config.items() if k in org_keys}
    overrides = {k: v for k, v in overrides.items() if k in member_keys}
    team_keys = writable_keys(domain, "team")
    team_config = {k: v for k, v in team_config.items() if k in team_keys}
    locked = [k for k in locked if k in org_keys and (k in member_keys or k in team_keys)]
    return _resolver.resolve(
        domain=domain,
        org_config=org_config,
        locked_keys=locked,
        user_overrides=overrides,
        presets=presets,
        team_config=team_config,
        team_source=f"team:{team_id}",
        accept=accept,
    )


async def resolve_setting(
    db_mgr: Any,
    org_id: str,
    domain: str,
    key: str,
    *,
    user_id: str | None = None,
    presets: Sequence[Preset] = (),
    team_id: str | None = None,
    accept: Callable[[Any], bool] | None = None,
) -> Resolved:
    """One key's value and provenance, with the session's presets (agent, bot, session choice)
    and, in a team's context, the team's defaults. ``accept`` refuses candidates of this key."""
    resolved = await resolve_settings(
        db_mgr, org_id, domain, user_id, presets, team_id, {key: accept} if accept else None
    )
    if key not in resolved.provenance:
        raise UndeclaredSettingError(f"{domain}.{key} is not declared in the settings registry")
    return resolved.provenance[key]


class UndeclaredSettingError(KeyError):
    """Runtime code read a setting the registry does not declare."""


class DeclaredSettings(dict[str, Any]):
    """The effective values of one domain, which only answers for keys the registry declares.

    A read of anything else is a feature that can never be configured (its value is always the
    code's fallback), so the tests (``MAJORDOME_STRICT_SETTINGS=1``) fail on it; in production it
    is logged once per key instead of taking a turn down.
    """

    def __init__(self, domain: str, values: dict[str, Any]) -> None:
        super().__init__(values)
        self.domain = domain

    def _undeclared(self, key: str) -> None:
        if key in specs_for(self.domain):
            return
        message = f"{self.domain}.{key} is not declared in the settings registry"
        if os.getenv("MAJORDOME_STRICT_SETTINGS") == "1":
            raise UndeclaredSettingError(message)
        if (self.domain, key) not in _reported_undeclared:
            _reported_undeclared.add((self.domain, key))
            logger.warning("%s; its value can never be configured", message)

    def __getitem__(self, key: str) -> Any:
        if key not in self:
            self._undeclared(key)
        return super().__getitem__(key)

    def get(self, key: str, default: Any = None) -> Any:
        if key not in self:
            self._undeclared(key)
        return super().get(key, default)


_reported_undeclared: set[tuple[str, str]] = set()


async def effective_settings(
    db_mgr: Any,
    org_id: str,
    domain: str,
    user_id: str | None = None,
    *,
    team_id: str | None = None,
) -> DeclaredSettings:
    """Just the effective values of :func:`resolve_settings`."""
    resolved = await resolve_settings(db_mgr, org_id, domain, user_id, team_id=team_id)
    return DeclaredSettings(domain, resolved.effective)
