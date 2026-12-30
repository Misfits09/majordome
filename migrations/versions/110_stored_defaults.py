"""Organizations follow the platform defaults again where they only held a copy of them.

Saving one organization setting used to store every value its page showed. A stored value equal
to the platform default is removed where nothing the organization gets changes
(``config_engine.stored_defaults``): not where the operator's environment or a lock could make a
difference.

The statements lift ``FORCE ROW LEVEL SECURITY``: the schema owner has no tenant and, without
``BYPASSRLS``, would see no row.

Revision ID: 110_stored_defaults
Revises: 107_login_failures
"""

from __future__ import annotations

import json
import time
from collections.abc import Sequence
from typing import Any

import sqlalchemy as sa
from alembic import op
from config_engine.stored_defaults import repeated_defaults

revision: str = "110_stored_defaults"
down_revision: str | None = "107_login_failures"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _json(value: Any) -> Any:
    return json.loads(value) if isinstance(value, str) else value


def upgrade() -> None:
    bind = op.get_bind()
    op.execute("ALTER TABLE org_settings NO FORCE ROW LEVEL SECURITY")
    rows = bind.execute(sa.text("SELECT id, domain, config, locked_keys FROM org_settings"))
    for row_id, domain, config, locked in list(rows):
        stored = _json(config) or {}
        repeated = repeated_defaults(domain, stored, _json(locked) or [])
        if not repeated:
            continue
        kept = {key: value for key, value in stored.items() if key not in repeated}
        bind.execute(
            sa.text(
                "UPDATE org_settings SET config = CAST(:config AS jsonb), updated_at = :now "
                "WHERE id = :id"
            ),
            {"config": json.dumps(kept), "now": int(time.time()), "id": row_id},
        )
    op.execute("ALTER TABLE org_settings FORCE ROW LEVEL SECURITY")


def downgrade() -> None:
    """The removed values were the defaults in force: there is nothing to put back."""
