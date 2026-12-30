"""Organization settings stored under a retired key move to the key that replaced it.

``056_settings_merge`` moved them, but saw no row when the schema owner has no ``BYPASSRLS``, so
the API went on reading the old keys. The value the new key already holds wins, as it did there;
a lock on an old key locks the new one.

Long tasks too: the API used to leave a finished one ``active``, which now reads as still running
by itself. All are closed; the next turn to reach its step limit opens one with fresh budgets.

The statements lift ``FORCE ROW LEVEL SECURITY``: the schema owner has no tenant.

Revision ID: 113_retired_setting_keys
Revises: 112_retention
"""

from __future__ import annotations

import json
import time
import uuid
from collections.abc import Callable, Sequence
from typing import Any

import sqlalchemy as sa
from alembic import op

revision: str = "113_retired_setting_keys"
down_revision: str | None = "112_retention"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _as_is(value: Any) -> Any:
    return value


# (domain, key, new domain, new key, how the value reads there)
_MOVES: tuple[tuple[str, str, str, str, Callable[[Any], Any]], ...] = (
    ("routing", "mode", "models", "routing_mode", _as_is),
    ("routing", "fast_model", "models", "fast_model", _as_is),
    ("routing", "economy_model", "models", "economy_model", _as_is),
    ("governance", "provider_allowlist", "models", "provider_allowlist", _as_is),
    ("governance", "zero_retention", "models", "zero_retention", _as_is),
    ("governance", "region", "models", "region", _as_is),
    (
        "budgets",
        "byok_policy",
        "models",
        "member_keys",
        lambda value: "preferred" if value == "user_keys" else "off",
    ),
    (
        "github",
        "pr_creation_policy",
        "github",
        "publish_as",
        lambda value: "bot" if value == "as_bot" else "member",
    ),
    (
        "github",
        "commit_signing_mode",
        "github",
        "signing",
        lambda value: {"github_app": "github", "gpg_key": "member_gpg"}.get(value, "none"),
    ),
)


def _json(value: Any) -> Any:
    return json.loads(value) if isinstance(value, str) else value


class _Row:
    def __init__(self, config: Any, locked: Any) -> None:
        self.config: dict[str, Any] = dict(_json(config) or {})
        self.locked: list[str] = list(_json(locked) or [])
        self.changed = False


def _move(rows: dict[tuple[str, str], _Row], org_id: str) -> None:
    for domain, key, new_domain, new_key, translate in _MOVES:
        old = rows.get((org_id, domain))
        if old is None or (key not in old.config and key not in old.locked):
            continue
        new = rows.setdefault((org_id, new_domain), _Row({}, []))
        if key in old.config:
            new.config.setdefault(new_key, translate(old.config.pop(key)))
        if key in old.locked:
            old.locked.remove(key)
            if new_key not in new.locked:
                new.locked.append(new_key)
        old.changed = new.changed = True


def _save(bind: Any, org_id: str, domain: str, row: _Row) -> None:
    values = {
        "org": org_id,
        "domain": domain,
        "config": json.dumps(row.config),
        "locked": json.dumps(row.locked),
        "now": int(time.time()),
    }
    updated = bind.execute(
        sa.text(
            "UPDATE org_settings SET config = CAST(:config AS jsonb), "
            "locked_keys = CAST(:locked AS jsonb), updated_at = :now "
            "WHERE org_id = :org AND domain = :domain"
        ),
        values,
    )
    if updated.rowcount == 0:
        bind.execute(
            sa.text(
                "INSERT INTO org_settings (id, org_id, domain, config, locked_keys, created_at, "
                "updated_at) VALUES (:id, :org, :domain, CAST(:config AS jsonb), "
                "CAST(:locked AS jsonb), :now, :now)"
            ),
            {**values, "id": f"org_cfg_{uuid.uuid4().hex[:12]}"},
        )


def upgrade() -> None:
    bind = op.get_bind()
    op.execute("ALTER TABLE org_settings NO FORCE ROW LEVEL SECURITY")
    stored = bind.execute(sa.text("SELECT org_id, domain, config, locked_keys FROM org_settings"))
    rows = {
        (org_id, domain): _Row(config, locked) for org_id, domain, config, locked in list(stored)
    }
    for org_id in {org for org, _ in rows}:
        _move(rows, org_id)
    for (org_id, domain), row in rows.items():
        if row.changed:
            _save(bind, org_id, domain, row)
    op.execute("ALTER TABLE org_settings FORCE ROW LEVEL SECURITY")
    _close_long_tasks(bind)


def _close_long_tasks(bind: Any) -> None:
    op.execute("ALTER TABLE session_goals NO FORCE ROW LEVEL SECURITY")
    bind.execute(
        sa.text(
            "UPDATE session_goals SET status = 'completed', completed_at = :now, "
            "updated_at = :now WHERE status = 'active'"
        ),
        {"now": int(time.time())},
    )
    op.execute("ALTER TABLE session_goals FORCE ROW LEVEL SECURITY")


def downgrade() -> None:
    """The earlier release reads the new keys: there is nothing to put back."""
