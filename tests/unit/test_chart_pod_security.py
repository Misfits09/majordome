"""Every pod of the chart meets the Kubernetes "restricted" Pod Security Standard."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
import yaml

from tests.chart import NEEDS_HELM, REPO_ROOT, environment, pod, render

pytestmark = NEEDS_HELM

Spec = dict[str, Any]


def _pods(documents: list[Spec]) -> Iterator[tuple[str, Spec]]:
    for document in documents:
        spec = document.get("spec", {})
        if document["kind"] in ("Deployment", "StatefulSet"):
            yield document["metadata"]["name"], spec["template"]["spec"]
        elif document["kind"] == "CronJob":
            yield document["metadata"]["name"], spec["jobTemplate"]["spec"]["template"]["spec"]


def _violations(spec: Spec) -> Iterator[str]:
    """The checks of the "restricted" profile that a chart can fail."""
    shared = spec.get("securityContext", {})
    for volume in spec.get("volumes", []):
        if "hostPath" in volume:
            yield f"hostPath volume {volume['name']}"
    for container in [*spec.get("initContainers", []), *spec["containers"]]:
        own = container.get("securityContext", {})
        name = container["name"]
        if own.get("allowPrivilegeEscalation") is not False:
            yield f"{name}: may escalate"
        if own.get("capabilities", {}).get("drop") != ["ALL"] or own["capabilities"].get("add"):
            yield f"{name}: keeps capabilities"
        if not own.get("runAsNonRoot", shared.get("runAsNonRoot")):
            yield f"{name}: may run as root"
        if own.get("runAsUser", shared.get("runAsUser")) in (None, 0):
            yield f"{name}: no user of its own"
        if own.get("seccompProfile", shared.get("seccompProfile")) != {"type": "RuntimeDefault"}:
            yield f"{name}: no seccomp profile"
        if own.get("readOnlyRootFilesystem") is not True:
            yield f"{name}: writable root filesystem"


@pytest.mark.parametrize(
    "values",
    [
        {},
        {"sandbox": {"snapshots": {"backup": {"enabled": True}}}},
        {"backend": {"attachments": {"persistence": {"enabled": False}}}},
    ],
)
def test_every_pod_is_restricted(tmp_path: Path, values: Spec) -> None:
    documents = render(tmp_path, values)

    found = {name: list(_violations(spec)) for name, spec in _pods(documents)}

    assert found == {name: [] for name in found}
    assert len(found) >= 4
    for component, kind in (("frontend", "Deployment"), ("postgres", "StatefulSet")):
        assert pod(documents, component, kind)["automountServiceAccountToken"] is False


def test_the_api_can_write_where_it_writes(tmp_path: Path) -> None:
    documents = render(tmp_path, {"backend": {"attachments": {"persistence": {"enabled": False}}}})
    spec = pod(documents, "backend")
    api = environment(documents, spec["containers"][0])

    for container in (spec["containers"][0], spec["initContainers"][-1]):
        mounts = {mount["mountPath"] for mount in container["volumeMounts"]}
        assert "/tmp" in mounts
    assert api["HOME"] == "/tmp"
    mounts = {mount["mountPath"] for mount in spec["containers"][0]["volumeMounts"]}
    assert api["MAJORDOME_ATTACHMENTS_DIR"] in mounts


def test_the_api_can_be_run_as_root_again(tmp_path: Path) -> None:
    user = {"runAsUser": 0, "runAsNonRoot": False}
    documents = render(tmp_path, {"backend": {"podSecurityContext": user}})
    spec = pod(documents, "backend")

    assert spec["securityContext"]["runAsUser"] == 0
    # Or the image would drop to its own user all the same.
    api = environment(documents, spec["containers"][0])
    assert api["MAJORDOME_RUN_AS_ROOT"] == "true"


def test_a_volume_is_handed_over_when_asked_to(tmp_path: Path) -> None:
    documents = render(tmp_path, {"backend": {"volumePermissions": {"enabled": True}}})

    first = pod(documents, "backend")["initContainers"][0]

    assert first["name"] == "volume-permissions"
    assert first["securityContext"]["runAsUser"] == 0
    assert first["securityContext"]["capabilities"]["add"] == ["CHOWN", "DAC_READ_SEARCH"]
    assert "10001:10001" in " ".join(first["command"])


@pytest.mark.parametrize("name", ["docker-compose.yml", "docker-compose.prod.yml"])
def test_compose_lets_the_api_stay_root(name: str) -> None:
    compose = yaml.safe_load((REPO_ROOT / "deploy" / name).read_text())
    given = compose["services"]["backend"]["environment"]

    assert given["MAJORDOME_RUN_AS_ROOT"] == "${MAJORDOME_RUN_AS_ROOT:-false}"
