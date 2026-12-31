"""The schema history is one line: two heads make `alembic upgrade head` refuse to run."""

from __future__ import annotations

import inspect
import re
from pathlib import Path

from alembic.config import Config
from alembic.script import ScriptDirectory

REPO_ROOT = Path(__file__).resolve().parents[2]


# What the release before may still use, taken away; or a column it does not know to fill.
_CONTRACTS = re.compile(
    r"drop_|rename|alter_column|nullable=False(?!, server_default)|create_unique|create_check"
    r"|\bDROP\b|\bRENAME\b|SET NOT NULL|\bTYPE\b|ADD CONSTRAINT|UNIQUE INDEX"
)


def _scripts() -> ScriptDirectory:
    config = Config(str(REPO_ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(REPO_ROOT / "migrations"))
    return ScriptDirectory.from_config(config)


def test_migrations_have_a_single_head() -> None:
    assert len(_scripts().get_heads()) == 1


def test_a_migration_said_to_only_add_takes_nothing_away() -> None:
    """The release before is rolled back to on the strength of ``expand_only``."""
    marked = [m for m in _scripts().walk_revisions() if getattr(m.module, "expand_only", False)]
    assert marked
    for migration in marked:
        source = " ".join(inspect.getsource(migration.module.upgrade).split())
        # Its own new tables may be as strict as they like.
        source = re.sub(r"op\.create_table\(.*?\) (?=op\.|$)", "", source)
        found = _CONTRACTS.search(source)
        assert found is None, (
            f"{migration.revision} is not expand_only: it has {found and found[0]}"
        )
