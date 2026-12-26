#!/usr/bin/env python3
"""Fail when the application served a route handler of the API to no test.

Each test run writes the handlers it saw answered (``pytest --route-hits=FILE``); this reads all of
them, so a handler counts whichever suite or CI shard ran it. Standard library only: CI runs it
with the runner's own Python.

Usage: check_route_coverage.py FILE_OR_DIRECTORY...
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

# A push through the git gateway is refused to everybody: a test can only see the refusal.
REFUSES_EVERYONE = frozenset(
    {
        "api.routers.git_gateway.receive_pack",
        "api.routers.git_gateway._serve_forge.<locals>.receive",
    }
)


def _reports(arguments: list[str]) -> list[Path]:
    found: list[Path] = []
    for argument in arguments:
        path = Path(argument)
        found.extend(sorted(path.rglob("*.json")) if path.is_dir() else [path])
    return [path for path in found if path.is_file()]


def never_run(reports: list[Path]) -> tuple[int, dict[str, list[str]]]:
    """How many handlers the application has, and the routes of those no report counts."""
    handlers: dict[str, list[str]] = {}
    run: set[str] = set()
    for report in reports:
        content = json.loads(report.read_text())
        handlers.update(content["handlers"])
        run.update(content["run"])
        run.update(REFUSES_EVERYONE.intersection(content["refused"]))
    return len(handlers), {name: handlers[name] for name in sorted(set(handlers) - run)}


def main(arguments: list[str]) -> int:
    reports = _reports(arguments)
    total, missing = never_run(reports)
    if not total:
        print(f"No route hits to read in: {' '.join(arguments) or '(nothing given)'}")
        return 1
    if missing:
        print(f"{len(missing)} of {total} route handlers are served to no test:\n")
        for name, routes in missing.items():
            print(f"  {', '.join(routes)}\n      {name}")
        print(
            "\nAdd a test that calls each one through the application as it starts "
            "(tests/support/real_app.py), with a caller it allows and one it refuses. A direct "
            "call, an application assembled by the test, a refusal or a failure does not count."
        )
        return 1
    print(f"Every route handler of {total} is served to a test ({len(reports)} reports).")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
