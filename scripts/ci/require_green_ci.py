#!/usr/bin/env python3
"""Hold a release until the CI workflow has passed on the commit that was tagged.

A tag is usually pushed on a merge commit whose run is still going, so this waits for it. Only
runs that execute every job count: a push or a manual run, never a pull request's (which skips
the jobs its changes do not need). Needs ``gh`` with ``actions: read``.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time

FULL_RUNS = ("push", "workflow_dispatch")


def ci_runs(repo: str, sha: str) -> list[dict[str, str]] | None:
    """The full CI runs of a commit; None when GitHub could not be asked."""
    command = ["gh", "run", "list", "--repo", repo, "--workflow", "ci.yml", "--commit", sha]
    command += ["--limit", "50", "--json", "status,conclusion,event,url"]
    try:
        listed = subprocess.run(command, capture_output=True, text=True, timeout=60, check=True)
        runs: list[dict[str, str]] = json.loads(listed.stdout)
    except (subprocess.SubprocessError, ValueError) as error:
        print(f"could not list the CI runs: {getattr(error, 'stderr', error)}", file=sys.stderr)
        return None
    return [run for run in runs if run["event"] in FULL_RUNS]


def wait_for_green(repo: str, sha: str, timeout: float, appear: float, interval: float) -> str:
    """Empty once a run passed, else why the release must stop."""
    started = time.monotonic()
    while True:
        runs = ci_runs(repo, sha)
        waited = time.monotonic() - started
        if runs:
            if any(run["conclusion"] == "success" for run in runs):
                return ""
            if all(run["status"] == "completed" for run in runs):
                return f"CI did not pass on {sha}: {runs[0]['conclusion']} ({runs[0]['url']})"
        elif runs is not None and waited >= appear:
            return f"CI never ran on {sha}: run the CI workflow on the tag, then this one again"
        if waited >= timeout:
            return f"CI had not passed on {sha} after {timeout / 60:.0f} minutes"
        print(f"waiting for CI on {sha} ({waited / 60:.0f} min)", flush=True)
        time.sleep(interval)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", required=True)
    parser.add_argument("--sha", required=True)
    parser.add_argument("--timeout", type=float, default=2700.0)
    parser.add_argument(
        "--appear", type=float, default=600.0, help="How long a run may take to show"
    )
    parser.add_argument("--interval", type=float, default=30.0)
    args = parser.parse_args()
    problem = wait_for_green(args.repo, args.sha, args.timeout, args.appear, args.interval)
    if problem:
        print(f"::error::{problem}", file=sys.stderr)
        return 1
    print(f"CI passed on {args.sha}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
