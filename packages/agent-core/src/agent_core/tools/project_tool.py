"""Where a project keeps its own Python tools.

``pytest``, ``ruff`` and ``mypy`` are usually installed in the project's environment, not on the
sandbox's ``PATH``: the lockfile says how to run them, else a virtualenv holds them.
"""

from __future__ import annotations

# A shell function for a command chain run in the project folder. ``__mj_find ruff`` sets
# MJ_RUN (``uv run --frozen``, ``poetry run`` or nothing) and MJ_BIN (empty when there is no such
# tool), from the folder up to the repository's root; run it with ``$MJ_RUN "$MJ_BIN" args``.
# A lockfile runner only counts when the lockfile names the tool.
FIND_PYTHON_TOOL = (
    "__mj_find() { MJ_RUN=; MJ_BIN=; d=$PWD; while :; do "
    'if grep -qsx "name = \\"$1\\"" "$d/uv.lock" && command -v uv >/dev/null 2>&1; '
    "then MJ_RUN='uv run --frozen'; MJ_BIN=$1; return 0; fi; "
    'if grep -qsx "name = \\"$1\\"" "$d/poetry.lock" && command -v poetry >/dev/null 2>&1; '
    "then MJ_RUN='poetry run'; MJ_BIN=$1; return 0; fi; "
    'if [ -x "$d/.venv/bin/$1" ]; then MJ_BIN="$d/.venv/bin/$1"; return 0; fi; '
    'if [ -e "$d/.git" ] || [ "$d" = /workspace ] || [ "$d" = / ]; then break; fi; '
    'd=$(dirname "$d"); done; '
    'if command -v "$1" >/dev/null 2>&1; then MJ_BIN=$1; fi; [ -n "$MJ_BIN" ]; }; '
)
