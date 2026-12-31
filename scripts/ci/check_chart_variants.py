#!/usr/bin/env python3
"""Render every way the documentation says to configure the chart, and check each result against
the Kubernetes schemas. Needs helm and kubeconform (``scripts/ci/install_tool.sh``).

Usage: ``uv run python scripts/ci/check_chart_variants.py --kubeconform PATH``
"""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
import textwrap
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parents[2]
CHART = ROOT / "deploy/helm/platform"
# The pages whose YAML blocks are values of this chart.
PAGES = ("doc/install/kubernetes.md", "doc/operate/helm-chart.md")
# The oldest Kubernetes the manifests are checked for.
KUBERNETES = "1.30.0"

# Switches the pages describe in prose or one at a time: everything optional, together.
EVERYTHING: dict[str, Any] = {
    "backend": {
        "autoscaling": {"enabled": True},
        "attachments": {"s3": {"bucket": "ci"}},
    },
    "mcpRunner": {"organizations": ["globex_com"]},
    "monitoring": {"prometheusRule": {"enabled": True}},
    "sandbox": {"snapshots": {"backup": {"enabled": True}}},
    "harness": {"toolsImage": "majordome-harness-tools:ci"},
    "ingress": {"tls": [{"hosts": ["ci.example"], "secretName": "tls"}]},
}


def variants() -> dict[str, dict[str, Any]]:
    """Every variant's values, on top of the CI secrets."""
    local = yaml.safe_load((CHART / "values.local.yaml").read_text())
    found: dict[str, dict[str, Any]] = {
        "defaults": {},
        "values.local.yaml": local,
        "everything": EVERYTHING,
    }
    for page in PAGES:
        text = (ROOT / page).read_text()
        for block in re.finditer(r"^( *)```yaml\n(.*?)^ *```", text, re.M | re.S):
            line = text.count("\n", 0, block.start()) + 1
            found[f"{page}:{line}"] = yaml.safe_load(textwrap.dedent(block[2]))
    return found


def check(values: dict[str, Any], kubeconform: str) -> str:
    """Empty when the chart renders these values into valid objects, else what is wrong."""
    render = subprocess.run(
        ["helm", "template", "ci", str(CHART), "-f", str(CHART / "ci/values.yaml"), "-f", "-"],
        input=yaml.safe_dump(values),
        capture_output=True,
        text=True,
    )
    if render.returncode:
        return render.stderr.strip()[-600:]
    validate = subprocess.run(
        # Custom resources (PrometheusRule) have no schema in the default location.
        [kubeconform, "-strict", "-kubernetes-version", KUBERNETES, "-ignore-missing-schemas"],
        input=render.stdout,
        capture_output=True,
        text=True,
    )
    return "" if not validate.returncode else (validate.stdout + validate.stderr).strip()[-600:]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--kubeconform", default="kubeconform")
    args = parser.parse_args()
    failed = 0
    found = variants()
    for name, values in found.items():
        problem = check(values, args.kubeconform)
        failed += bool(problem)
        print(f"{name}: {problem or 'ok'}")
    print(f"{len(found) - failed} of {len(found)} variants are valid")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
