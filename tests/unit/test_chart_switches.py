"""Switches of the Helm chart, spelled the way the documentation spells them."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.skipif(shutil.which("helm") is None, reason="helm not installed")
@pytest.mark.parametrize(
    ("written", "policy"),
    [("off", "off"), ('"off"', "off"), ("report-only", "report-only"), ("on", "enforce")],
)
def test_the_content_security_policy_can_be_switched_off_in_a_values_file(
    tmp_path: Path, written: str, policy: str
) -> None:
    values = tmp_path / "values.yaml"
    values.write_text(f"frontend:\n  contentSecurityPolicy: {written}\n")
    chart = "deploy/helm/platform"
    command = ["helm", "template", "t", chart, "-f", f"{chart}/ci/values.yaml", "-f", str(values)]
    command += ["--show-only", "templates/frontend/deployment.yaml"]
    rendered = subprocess.run(command, cwd=REPO_ROOT, capture_output=True, text=True, check=True)
    container = yaml.safe_load(rendered.stdout)["spec"]["template"]["spec"]["containers"][0]
    environment = {variable["name"]: variable.get("value") for variable in container["env"]}
    assert environment["MAJORDOME_CONTENT_SECURITY_POLICY"] == policy
