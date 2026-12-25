"""The chart gives the API and each organization's MCP runner the same token."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml
from api.services.mcp_runner import runner_config

REPO_ROOT = Path(__file__).resolve().parents[2]
CHART = "deploy/helm/platform"
VALUES = {
    "mcpRunner": {
        "organizations": [
            "generated_org",
            {"id": "written_org", "token": "invented-token-of-the-written-org"},
            {"id": "managed_org", "existingSecret": "vault-runner", "existingSecretKey": "TOKEN"},
        ]
    }
}
MANAGED = {("vault-runner", "TOKEN"): "invented-token-of-the-managed-org"}


def _render(values: Path) -> list[dict[str, Any]]:
    command = ["helm", "template", "t", CHART, "-f", f"{CHART}/ci/values.yaml", "-f", str(values)]
    rendered = subprocess.run(command, cwd=REPO_ROOT, capture_output=True, text=True, check=True)
    return [document for document in yaml.safe_load_all(rendered.stdout) if document]


def _environment(deployment: dict[str, Any], secrets: dict[tuple[str, str], str]) -> dict[str, str]:
    """What the container receives: secrets read, then ``$(NAME)`` replaced as Kubernetes does."""
    environment: dict[str, str] = {}
    for variable in deployment["spec"]["template"]["spec"]["containers"][0]["env"]:
        reference = variable.get("valueFrom", {}).get("secretKeyRef")
        value = variable.get("value", "")
        if reference:
            value = secrets.get((reference["name"], reference["key"]), "")
        for name, known in environment.items():
            value = value.replace(f"$({name})", known)
        environment[variable["name"]] = value
    return environment


def _checksums(deployment: dict[str, Any]) -> dict[str, str]:
    annotations = deployment["spec"]["template"]["metadata"].get("annotations") or {}
    return {key: value for key, value in annotations.items() if key.startswith("checksum/")}


@pytest.mark.skipif(shutil.which("helm") is None, reason="helm not installed")
def test_every_organizations_runner_and_the_api_hold_the_same_token(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    values = tmp_path / "values.yaml"
    values.write_text(json.dumps(VALUES))
    documents = _render(values)
    secrets = dict(MANAGED)
    for document in documents:
        if document["kind"] == "Secret":
            for key, value in document.get("stringData", {}).items():
                secrets[(document["metadata"]["name"], key)] = value
    deployments = {d["metadata"]["name"]: d for d in documents if d["kind"] == "Deployment"}
    runners = {
        environment["MCP_RUNNER_ORG_ID"]: (name, environment["MCP_RUNNER_TOKEN"])
        for name, deployment in deployments.items()
        if "MCP_RUNNER_ORG_ID" in (environment := _environment(deployment, secrets))
    }
    backend = _environment(deployments["t-majordome-backend"], secrets)
    for name in ("MCP_RUNNERS", "MCP_RUNNER_TOKEN"):
        monkeypatch.setenv(name, backend[name])

    assert set(runners) == {"", "generated_org", "written_org", "managed_org"}
    for org in ("generated_org", "written_org", "managed_org"):
        config, (name, token) = runner_config(org), runners[org]
        assert config is not None and len(token) >= 16
        assert (config.url, config.token) == (f"http://{name}:8100", token)
    assert runners["written_org"][1] == "invented-token-of-the-written-org"
    assert runners["managed_org"][1] == MANAGED[("vault-runner", "TOKEN")]

    # Rendered without the cluster, a generated token changes: both of its holders restart.
    again = {d["metadata"]["name"]: d for d in _render(values) if d["kind"] == "Deployment"}
    restarted = {
        name for name in deployments if _checksums(deployments[name]) != _checksums(again[name])
    }
    assert restarted == {"t-majordome-backend", runners["generated_org"][0]}
