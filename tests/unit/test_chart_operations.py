"""What an operator sets reaches the pods, and the chart does not get in the way of the cluster."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from tests.chart import NEEDS_HELM, environment, named, pod, render, template

pytestmark = NEEDS_HELM

BUCKET = {"attachments": {"s3": {"bucket": "uploads"}}}


def test_every_key_of_the_backends_env_reaches_it(tmp_path: Path) -> None:
    given = {
        "SANDBOX_CPU_LIMIT": "250m",
        "A_VARIABLE_OF_ANOTHER_RELEASE": 50000000,
        "AN_EMPTY_ONE": "",  # unset, as for the keys read by name
        "LOG_LEVEL": "ignored: backend.logLevel says",
        "SOME_PLUGIN_API_KEY": "invented-plugin-key",
    }
    documents = render(tmp_path, {"backend": {"env": given}})

    api = environment(documents, pod(documents, "backend")["containers"][0])
    config = named(documents, "ConfigMap", "t-majordome-config")["data"]
    assert api["SANDBOX_CPU_LIMIT"] == "250m"
    assert api["A_VARIABLE_OF_ANOTHER_RELEASE"] == "50000000"
    assert "AN_EMPTY_ONE" not in api
    assert api["LOG_LEVEL"] == "INFO"
    # A credential is for the API alone: the web app reads the ConfigMap.
    assert api["SOME_PLUGIN_API_KEY"] == "invented-plugin-key"
    assert "SOME_PLUGIN_API_KEY" not in config


@pytest.mark.parametrize(
    ("limit", "allowed"), [(None, "30m"), ("104857600", "105m"), ("1048576", "30m")]
)
def test_the_ingress_lets_an_upload_of_the_largest_size_through(
    tmp_path: Path, limit: str | None, allowed: str
) -> None:
    env = {"MAJORDOME_ATTACHMENT_MAX_BYTES": limit} if limit else {}
    documents = render(tmp_path, {"backend": {"env": env}})

    ingress = named(documents, "Ingress", "t-majordome")["metadata"]["annotations"]
    assert ingress["nginx.ingress.kubernetes.io/proxy-body-size"] == allowed


def test_a_body_size_the_operator_wrote_stays(tmp_path: Path) -> None:
    values = {"ingress": {"annotations": {"nginx.ingress.kubernetes.io/proxy-body-size": "1g"}}}

    ingress = named(render(tmp_path, values), "Ingress", "t-majordome")

    assert ingress["metadata"]["annotations"]["nginx.ingress.kubernetes.io/proxy-body-size"] == "1g"


def test_uninstalling_keeps_the_workspaces_and_an_existing_namespace_can_be_used(
    tmp_path: Path,
) -> None:
    namespace = named(render(tmp_path), "Namespace", "agent-sandboxes")["metadata"]
    assert namespace["annotations"]["helm.sh/resource-policy"] == "keep"
    assert namespace["labels"]["pod-security.kubernetes.io/enforce"] == "baseline"

    documents = render(tmp_path, {"sandbox": {"createNamespace": False}})

    assert not [d for d in documents if d["kind"] == "Namespace"]
    assert named(documents, "RoleBinding", "t-majordome-sandbox-controller-binding")


@pytest.mark.parametrize(
    ("backend", "budget"),
    [
        ({}, False),
        ({"replicas": 2, **BUCKET}, True),
        ({"autoscaling": {"enabled": True}, **BUCKET}, False),
        ({"autoscaling": {"enabled": True, "minReplicas": 2}, **BUCKET}, True),
        ({"podDisruptionBudget": {"blockDrains": True}}, True),
        ({"replicas": 2, "podDisruptionBudget": {"enabled": False}, **BUCKET}, False),
    ],
)
def test_a_disruption_budget_never_blocks_the_drain_of_the_only_pod(
    tmp_path: Path, backend: dict[str, Any], budget: bool
) -> None:
    documents = render(tmp_path, {"backend": backend})

    assert bool([d for d in documents if d["kind"] == "PodDisruptionBudget"]) is budget


PLACEMENT = {
    "nodeSelector": {"pool": "platform"},
    "tolerations": [{"key": "platform", "operator": "Exists"}],
    "affinity": {"nodeAffinity": {"requiredDuringSchedulingIgnoredDuringExecution": {}}},
    "topologySpreadConstraints": [
        {"maxSkew": 1, "topologyKey": "zone", "whenUnsatisfiable": "ScheduleAnyway"}
    ],
    "extraVolumes": [{"name": "corporate-ca", "secret": {"secretName": "ca"}}],
    "extraVolumeMounts": [{"name": "corporate-ca", "mountPath": "/etc/corporate"}],
}


def test_every_pod_takes_registry_credentials_placement_and_volumes(tmp_path: Path) -> None:
    components = ("backend", "frontend", "mcpRunner", "postgresql")
    values: dict[str, Any] = {name: PLACEMENT for name in components}
    values["global"] = {"imagePullSecrets": ["internal-registry", {"name": "mirror"}]}
    values["sandbox"] = {"snapshots": {"backup": {"enabled": True}}}
    documents = render(tmp_path, values)

    pods = [
        pod(documents, "backend"),
        pod(documents, "frontend"),
        pod(documents, "mcp-runner"),
        pod(documents, "postgres", "StatefulSet"),
    ]
    backup = named(documents, "CronJob", "t-majordome-workspace-backup")["spec"]
    pull = [{"name": "internal-registry"}, {"name": "mirror"}]
    assert backup["jobTemplate"]["spec"]["template"]["spec"]["imagePullSecrets"] == pull
    for spec in pods:
        assert spec["imagePullSecrets"] == pull
        for key in ("nodeSelector", "tolerations", "affinity", "topologySpreadConstraints"):
            assert spec[key] == PLACEMENT[key], key
        assert PLACEMENT["extraVolumes"][0] in spec["volumes"]
        assert PLACEMENT["extraVolumeMounts"][0] in spec["containers"][0]["volumeMounts"]
    migrate = pods[0]["initContainers"][-1]
    assert PLACEMENT["extraVolumeMounts"][0] in migrate["volumeMounts"]


@pytest.mark.parametrize(
    ("values", "expected"),
    [
        ({}, None),
        ({"global": {"airGapped": True}}, "0"),
        (
            {
                "global": {"airGapped": True},
                "backend": {"env": {"MAJORDOME_PROVIDER_CATALOGUE": "1"}},
            },
            "1",
        ),
    ],
)
def test_an_air_gapped_install_does_not_fetch_the_model_catalogue(
    tmp_path: Path, values: dict[str, Any], expected: str | None
) -> None:
    documents = render(tmp_path, values)

    api = environment(documents, pod(documents, "backend")["containers"][0])
    assert api.get("MAJORDOME_PROVIDER_CATALOGUE") == expected


def test_the_chart_renders_with_values_from_before_these_settings(tmp_path: Path) -> None:
    """``helm upgrade --reuse-values`` renders without the new chart's defaults."""
    missing = (
        "postgresql.networkPolicy=null",
        "postgresql.syncPasswords=null",
        "postgresql.appPassword=null",
        "sandbox.createNamespace=null",
        "sandbox.podSecurity=null",
        "backend.podSecurityContext=null",
        "backend.securityContext=null",
        "frontend.podSecurityContext=null",
        "frontend.securityContext=null",
        "postgresql.podSecurityContext=null",
        "postgresql.securityContext=null",
        "backend.volumePermissions=null",
        "sandbox.snapshots.backup.orphanDays=null",
    )
    flags = [part for name in missing for part in ("--set", name)]

    rendered = template(tmp_path, None, *flags)

    assert rendered.returncode == 0, rendered.stderr
    assert "kind: Namespace" in rendered.stdout


def test_a_sandbox_reaches_the_git_listener_and_not_the_api(tmp_path: Path) -> None:
    documents = render(tmp_path)
    backend = pod(documents, "backend")["containers"][0]
    api = environment(documents, backend)
    ports = {p["name"]: p["containerPort"] for p in backend["ports"]}
    egress = named(documents, "NetworkPolicy", "sandbox-default-egress")["spec"]["egress"]
    opened = {
        port["port"]
        for rule in egress
        for port in rule.get("ports", [])
        if any("namespaceSelector" in peer for peer in rule.get("to", [])) and port["port"] != 53
    }

    assert opened == {int(api["MAJORDOME_GIT_LISTENER_PORT"])} == {ports["git"]}
    assert ports["git"] != ports["http"]
    assert int(api["MAJORDOME_PLATFORM_POD_PORT"]) == ports["git"]
    assert api["MAJORDOME_GIT_GATEWAY_URL"].endswith(f":{ports['git']}")
