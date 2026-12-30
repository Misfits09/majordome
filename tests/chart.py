"""Render the Helm chart, and read what a container of it would receive from Kubernetes."""

from __future__ import annotations

import base64
import json
import re
import shutil
import subprocess
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
CHART = REPO_ROOT / "deploy/helm/platform"
NEEDS_HELM = pytest.mark.skipif(shutil.which("helm") is None, reason="helm not installed")

Document = dict[str, Any]

# What the chart's objects are, for the discovery Helm reads before it renders against a cluster.
_KINDS = {
    "v1": "ConfigMap LimitRange Namespace PersistentVolumeClaim ResourceQuota Secret Service "
    "ServiceAccount",
    "apps/v1": "Deployment StatefulSet",
    "autoscaling/v2": "HorizontalPodAutoscaler",
    "batch/v1": "CronJob",
    "networking.k8s.io/v1": "Ingress NetworkPolicy",
    "policy/v1": "PodDisruptionBudget",
    "rbac.authorization.k8s.io/v1": "Role RoleBinding",
}


def helm(*arguments: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["helm", *arguments], capture_output=True, text=True, check=False)


def template(
    tmp_path: Path, values: Document | None = None, *flags: str
) -> subprocess.CompletedProcess[str]:
    """``helm template`` of release ``t`` with the CI secrets and these values."""
    given = tmp_path / "given.yaml"
    given.write_text(json.dumps(values or {}))
    ci = str(CHART / "ci/values.yaml")
    return helm("template", "t", str(CHART), "-f", ci, "-f", str(given), *flags)


def _plural(kind: str) -> str:
    return kind.lower() + ("es" if kind.endswith("s") else "s")


def _root(group_version: str) -> str:
    return f"/api/{group_version}" if group_version == "v1" else f"/apis/{group_version}"


def _api(held: tuple[Document, ...]) -> dict[str, Document]:
    """The answers of an API server that holds these objects, by path."""
    groups = [
        {
            "name": version.split("/")[0],
            "versions": [{"groupVersion": version, "version": version.split("/")[1]}],
        }
        for version in _KINDS
        if "/" in version
    ]
    answers: dict[str, Document] = {
        "/version": {"major": "1", "minor": "31", "gitVersion": "v1.31.0"},
        "/api": {"kind": "APIVersions", "versions": ["v1"]},
        "/apis": {"kind": "APIGroupList", "apiVersion": "v1", "groups": groups},
    }
    for version, kinds in _KINDS.items():
        resources = [
            {
                "name": _plural(kind),
                "kind": kind,
                "namespaced": kind != "Namespace",
                "verbs": ["get", "list"],
            }
            for kind in kinds.split()
        ]
        answers[_root(version)] = {
            "kind": "APIResourceList",
            "apiVersion": "v1",
            "groupVersion": version,
            "resources": resources,
        }
    secrets = [o for o in held if o["kind"] == "Secret"]
    answers["/api/v1/namespaces/default/secrets"] = {
        "kind": "SecretList",
        "apiVersion": "v1",
        "metadata": {},
        "items": secrets,
    }
    for found in held:
        root = f"{_root(found['apiVersion'])}/namespaces/default"
        answers[f"{root}/{_plural(found['kind'])}/{found['metadata']['name']}"] = found
    return answers


def secret(name: str, **data: str) -> Document:
    return {
        "apiVersion": "v1",
        "kind": "Secret",
        # As Helm marks what it made, so that one of the release's own names can be there.
        "metadata": {
            "name": name,
            "namespace": "default",
            "labels": {"app.kubernetes.io/managed-by": "Helm"},
            "annotations": {
                "meta.helm.sh/release-name": "t",
                "meta.helm.sh/release-namespace": "default",
            },
        },
        "data": {key: base64.b64encode(value.encode()).decode() for key, value in data.items()},
    }


@contextmanager
def cluster(tmp_path: Path, *held: Document) -> Iterator[tuple[str, ...]]:
    """Flags that make ``template`` read a cluster holding these objects, as ``helm upgrade``
    does. Without them it reads none, as Argo CD."""
    answers = _api(held)

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            pass

        def do_GET(self) -> None:
            found = answers.get(self.path.split("?")[0])
            missing = {"kind": "Status", "apiVersion": "v1", "reason": "NotFound", "code": 404}
            body = json.dumps(found or missing).encode()
            self.send_response(200 if found else 404)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    address = f"http://127.0.0.1:{server.server_port}"
    config = {
        "apiVersion": "v1",
        "kind": "Config",
        "clusters": [{"name": "fake", "cluster": {"server": address}}],
        "users": [{"name": "fake", "user": {}}],
        "contexts": [{"name": "fake", "context": {"cluster": "fake", "user": "fake"}}],
        "current-context": "fake",
    }
    kubeconfig = tmp_path / "kubeconfig.json"
    kubeconfig.write_text(json.dumps(config))
    try:
        yield ("--dry-run=server", "--disable-openapi-validation", f"--kubeconfig={kubeconfig}")
    finally:
        server.shutdown()
        server.server_close()


def render(tmp_path: Path, values: Document | None = None, *flags: str) -> list[Document]:
    rendered = template(tmp_path, values, *flags)
    assert rendered.returncode == 0, rendered.stderr
    return [document for document in yaml.safe_load_all(rendered.stdout) if document]


def named(documents: list[Document], kind: str, name: str) -> Document:
    (found,) = [d for d in documents if d["kind"] == kind and d["metadata"]["name"] == name]
    return found


def pod(documents: list[Document], component: str, kind: str = "Deployment") -> Document:
    return named(documents, kind, f"t-majordome-{component}")["spec"]["template"]["spec"]


def _secret_data(secret: Document) -> dict[str, str]:
    data = {k: base64.b64decode(v).decode() for k, v in secret.get("data", {}).items()}
    return {**data, **secret.get("stringData", {})}


def environment(
    documents: list[Document],
    container: Document,
    external: dict[str, dict[str, str]] | None = None,
) -> dict[str, str]:
    """``envFrom`` then ``env``, secrets read and ``$(NAME)`` replaced as Kubernetes does.

    ``external``: the Secrets the operator made, which the chart only names.
    """
    sources: dict[tuple[str, str], dict[str, str]] = {}
    for document in documents:
        key = (document["kind"], document["metadata"]["name"])
        if document["kind"] == "ConfigMap":
            sources[key] = document.get("data", {})
        elif document["kind"] == "Secret":
            sources[key] = _secret_data(document)
    for name, data in (external or {}).items():
        sources[("Secret", name)] = data

    found: dict[str, str] = {}
    for source in container.get("envFrom", []):
        for field, kind in (("configMapRef", "ConfigMap"), ("secretRef", "Secret")):
            if field in source:
                found.update(sources[(kind, source[field]["name"])])
    for variable in container.get("env", []):
        reference = variable.get("valueFrom", {}).get("secretKeyRef")
        if reference:
            found[variable["name"]] = sources[("Secret", reference["name"])][reference["key"]]
            continue
        found[variable["name"]] = re.sub(
            r"\$\((\w+)\)",
            lambda match: found.get(match.group(1), match.group(0)),
            variable.get("value", ""),
        )
    return found
