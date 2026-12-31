"""The migrations of this checkout, for tests that build on them."""

from pathlib import Path

from alembic.script import ScriptDirectory


def head_revision() -> str:
    head = ScriptDirectory(str(Path(__file__).parents[2] / "migrations")).get_current_head()
    assert head is not None
    return head
