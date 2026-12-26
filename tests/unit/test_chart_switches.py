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


@pytest.mark.skipif(shutil.which("helm") is None, reason="helm not installed")
@pytest.mark.parametrize(
    ("switch", "value"),
    [
        ("MAJORDOME_TERMINAL_RECONNECT_SECONDS", "0"),  # closes a terminal at once
        ("SANDBOX_KEEP_TERMINAL_PROCESSES", "true"),
        ("SANDBOX_FILE_TOOLS_AS_ROOT", "true"),
    ],
)
def test_a_sandbox_switch_set_on_the_command_line_reaches_the_api(switch: str, value: str) -> None:
    chart = "deploy/helm/platform"
    command = ["helm", "template", "t", chart, "-f", f"{chart}/ci/values.yaml"]
    command += ["--set", f"backend.env.{switch}={value}"]
    command += ["--show-only", "templates/configmap.yaml"]
    rendered = subprocess.run(command, cwd=REPO_ROOT, capture_output=True, text=True, check=True)
    assert yaml.safe_load(rendered.stdout)["data"][switch] == value
