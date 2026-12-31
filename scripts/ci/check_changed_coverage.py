#!/usr/bin/env python3
"""Fail when a function that a change adds or edits never ran in any test.

Reads a ``coverage json`` report and ``git diff`` against the base commit. A function of four
statements or more counts; one that cannot be reached from the tests says so with coverage's
own ``# pragma: no cover``. The changed lines no test ran are listed for the reviewer.

Usage: ``check_changed_coverage.py --base <commit> --report coverage.json``
"""

from __future__ import annotations

import argparse
import ast
import json
import re
import subprocess
import sys
from pathlib import Path
from typing import TypedDict

SOURCES = ("apps/api/src/", "packages/", "specifications/")
SMALLEST_FUNCTION = 4
LISTED_FILES = 40
HUNK = re.compile(r"^@@ .* \+(\d+)(?:,(\d+))? @@")


class FileReport(TypedDict):
    executed_lines: list[int]
    missing_lines: list[int]
    excluded_lines: list[int]


def changed_lines(base: str) -> dict[str, set[int]]:
    """The lines each source file gained or changed since ``base``."""
    command = ["git", "diff", "--unified=0", "--no-color", "--diff-filter=d", f"{base}...HEAD"]
    diff = subprocess.run(
        [*command, "--", "*.py"], capture_output=True, text=True, check=True
    ).stdout
    changed: dict[str, set[int]] = {}
    path = ""
    for line in diff.splitlines():
        if line.startswith("+++ "):
            path = line[6:]
        elif (hunk := HUNK.match(line)) and path.startswith(SOURCES) and "/tests/" not in path:
            first, count = int(hunk[1]), int(hunk[2] or 1)
            changed.setdefault(path, set()).update(range(first, first + count))
    return changed


def _statements(function: ast.FunctionDef | ast.AsyncFunctionDef) -> int:
    return sum(isinstance(node, ast.stmt) for node in ast.walk(function)) - 1


def never_run(path: str, lines: set[int], report: FileReport | None) -> list[str]:
    """The changed functions of a file of which no line ran."""
    found = []
    executed = set(report["executed_lines"]) if report else set()
    excluded = set(report["excluded_lines"]) if report else set()
    for node in ast.walk(ast.parse(Path(path).read_text(), path)):
        if not isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            continue
        # From the first statement inside: the `def` line runs when the module is imported.
        body = set(range(node.body[0].lineno, (node.end_lineno or node.lineno) + 1))
        touched = lines & set(range(node.lineno, (node.end_lineno or node.lineno) + 1))
        if not touched or _statements(node) < SMALLEST_FUNCTION:
            continue
        if not body & executed and not body <= excluded and node.body[0].lineno not in excluded:
            found.append(f"{path}:{node.lineno} {node.name}")
    return found


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", required=True)
    parser.add_argument("--report", required=True)
    args = parser.parse_args()
    files: dict[str, FileReport] = json.loads(Path(args.report).read_text())["files"]
    untested: list[str] = []
    ran = missed = 0
    gaps: list[str] = []
    for path, lines in sorted(changed_lines(args.base).items()):
        report = files.get(path)
        untested += never_run(path, lines, report)
        if report is None:
            continue
        missing = sorted(lines & set(report["missing_lines"]))
        ran += len(lines & set(report["executed_lines"]))
        missed += len(missing)
        if missing:
            gaps.append(f"  {path}: {', '.join(map(str, missing[:20]))}")
    if ran + missed:
        print(f"{100 * ran / (ran + missed):.0f}% of the changed lines ran in a test.")
        print("\n".join(gaps[:LISTED_FILES]))
    if not untested:
        return 0
    print("\nThese changed functions never ran in any test:", file=sys.stderr)
    print("\n".join(f"  {name}" for name in untested), file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
