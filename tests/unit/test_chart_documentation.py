"""The YAML of the Helm page says what the chart reads."""

from __future__ import annotations

import re
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
import yaml

from tests.chart import CHART, NEEDS_HELM, REPO_ROOT, environment, pod, render

PAGE = REPO_ROOT / "doc/operate/helm-chart.md"
BLOCKS = [
    yaml.safe_load(block)
    for block in re.findall(r"^```yaml\n(.*?)^```", PAGE.read_text(), re.M | re.S)
]
# Maps whose keys the operator chooses, or that Kubernetes defines.
FREE = {
    "backend.env",
    "backend.resources",
    "frontend.resources",
    "sandbox.profiles",
    "ingress.annotations",
}


def _unknown(written: Any, known: Any, path: str = "") -> Iterator[str]:
    if not isinstance(written, dict) or path in FREE or path.endswith("odeSelector"):
        return
    for key, value in written.items():
        here = f"{path}.{key}".lstrip(".")
        if not isinstance(known, dict) or (known and key not in known):
            yield here
        elif known:
            yield from _unknown(value, known[key], here)


@pytest.mark.parametrize("block", BLOCKS)
def test_the_page_names_only_values_the_chart_has(block: dict[str, Any]) -> None:
    values = yaml.safe_load((CHART / "values.yaml").read_text())

    assert list(_unknown(block, values)) == []


@NEEDS_HELM
def test_the_production_example_of_the_page_offers_a_way_to_sign_in(tmp_path: Path) -> None:
    (example,) = [b for b in BLOCKS if "global" in b and "auth" in b]
    example["backend"]["encryption"]["masterKey"] = "invented-master-key-0123456789abcdef"
    example["auth"]["sessionSecret"] = "invented-session-secret-0123456789abcdef"
    documents = render(tmp_path, example)

    api = environment(documents, pod(documents, "backend")["containers"][0])

    assert api.get("OIDC_ISSUER") or api.get("LOCAL_AUTH_ENABLED") == "true"
