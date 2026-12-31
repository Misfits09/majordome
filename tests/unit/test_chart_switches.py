"""Switches of the Helm chart, spelled the way the documentation spells them."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path
from typing import Any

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
        ("MAJORDOME_CLUSTER_COORDINATION", "off"),
        ("MAJORDOME_DB_POOL_SIZE", "3"),
        ("MAJORDOME_DB_MAX_OVERFLOW", "0"),
        ("MAJORDOME_DB_COMMAND_TIMEOUT_SECONDS", "0"),
    ],
)
def test_a_sandbox_switch_set_on_the_command_line_reaches_the_api(switch: str, value: str) -> None:
    chart = "deploy/helm/platform"
    command = ["helm", "template", "t", chart, "-f", f"{chart}/ci/values.yaml"]
    command += ["--set", f"backend.env.{switch}={value}"]
    command += ["--show-only", "templates/configmap.yaml"]
    rendered = subprocess.run(command, cwd=REPO_ROOT, capture_output=True, text=True, check=True)
    assert yaml.safe_load(rendered.stdout)["data"][switch] == value


@pytest.mark.skipif(shutil.which("helm") is None, reason="helm not installed")
@pytest.mark.parametrize("written", ["50000000", '"50000000"'])
def test_the_limits_of_a_followed_skill_reach_the_api(tmp_path: Path, written: str) -> None:
    names = [f"MAJORDOME_SKILL_SOURCE_MAX_{name}" for name in ("FILES", "BYTES", "SKILLS")]
    values = tmp_path / "values.yaml"
    values.write_text("backend:\n  env:\n" + "".join(f"    {n}: {written}\n" for n in names))
    chart = "deploy/helm/platform"
    command = ["helm", "template", "t", chart, "-f", f"{chart}/ci/values.yaml", "-f", str(values)]
    command += ["--show-only", "templates/configmap.yaml"]
    rendered = subprocess.run(command, cwd=REPO_ROOT, capture_output=True, text=True, check=True)
    data = yaml.safe_load(rendered.stdout)["data"]
    assert [data.get(n) for n in names] == ["50000000"] * 3


def _render(*settings: str) -> subprocess.CompletedProcess[str]:
    chart = "deploy/helm/platform"
    command = ["helm", "template", "t", chart, "-f", f"{chart}/ci/values.yaml"]
    for setting in settings:
        command += ["--set", setting]
    return subprocess.run(command, cwd=REPO_ROOT, capture_output=True, text=True, check=False)


def _backend(rendered: str) -> tuple[dict[str, Any], dict[str, Any], list[str]]:
    """The backend deployment, what its container reads from the chart, and the claims."""
    documents = [d for d in yaml.safe_load_all(rendered) if d]
    named = {(d["kind"], d["metadata"]["name"]): d for d in documents}
    deployment = named[("Deployment", "t-majordome-backend")]["spec"]
    environment = {
        **named[("ConfigMap", "t-majordome-config")]["data"],
        **named[("Secret", "t-majordome-secrets")]["stringData"],
    }
    claims = [n for kind, n in named if kind == "PersistentVolumeClaim" and "attach" in n]
    return deployment, environment, claims


@pytest.mark.skipif(shutil.which("helm") is None, reason="helm not installed")
def test_without_a_bucket_uploads_are_on_a_volume_of_the_one_backend() -> None:
    deployment, environment, claims = _backend(_render().stdout)
    container = deployment["template"]["spec"]["containers"][0]

    assert claims == ["t-majordome-attachments"]
    assert {"name": "attachments", "mountPath": environment["MAJORDOME_ATTACHMENTS_DIR"]} in (
        container["volumeMounts"]
    )
    assert deployment["strategy"] == {"type": "Recreate"}


@pytest.mark.skipif(shutil.which("helm") is None, reason="helm not installed")
def test_an_upgrade_reusing_values_from_before_attachments_still_renders() -> None:
    rendered = _render("backend.attachments=null")

    assert rendered.returncode == 0, rendered.stderr
    assert _backend(rendered.stdout)[2] == ["t-majordome-attachments"]


@pytest.mark.skipif(shutil.which("helm") is None, reason="helm not installed")
@pytest.mark.parametrize(
    "several",
    [
        "backend.replicas=2",
        "backend.autoscaling.enabled=true",
        # Values written when autoscaling was on by default only say how far.
        "backend.autoscaling.minReplicas=3",
        "backend.autoscaling.maxReplicas=10",
    ],
)
def test_several_backends_are_refused_without_a_bucket(several: str) -> None:
    refused = _render(several)

    assert refused.returncode != 0
    assert "needs S3 for uploaded files" in refused.stderr

    with_bucket = _render(
        several,
        "backend.attachments.s3.bucket=uploads",
        "backend.attachments.s3.endpointUrl=http://minio:9000",
        "backend.attachments.s3.existingSecret=s3-keys",
    )
    deployment, environment, claims = _backend(with_bucket.stdout)
    container = deployment["template"]["spec"]["containers"][0]
    from_secret = {v["name"] for v in container["env"] if "valueFrom" in v}

    assert environment["MAJORDOME_ATTACHMENTS_S3_BUCKET"] == "uploads"
    assert environment["MAJORDOME_ATTACHMENTS_S3_ENDPOINT_URL"] == "http://minio:9000"
    assert {
        "MAJORDOME_ATTACHMENTS_S3_ACCESS_KEY_ID",
        "MAJORDOME_ATTACHMENTS_S3_SECRET_ACCESS_KEY",
    } <= from_secret
    assert ("kind: HorizontalPodAutoscaler" in with_bucket.stdout) == ("autoscaling" in several)
    assert ("replicas" in deployment) == ("autoscaling" not in several)
    assert environment["MAJORDOME_EVENT_BUS"] == "postgres"
    assert claims == []
    assert "attachments" not in {mount["name"] for mount in container["volumeMounts"]}
    assert deployment["strategy"]["type"] == "RollingUpdate"


@pytest.mark.skipif(shutil.which("helm") is None, reason="helm not installed")
def test_autoscaling_switched_off_stays_off_whatever_its_other_settings() -> None:
    rendered = _render("backend.autoscaling.enabled=false", "backend.autoscaling.minReplicas=3")

    assert _backend(rendered.stdout)[0]["replicas"] == 1
    assert "kind: HorizontalPodAutoscaler" not in rendered.stdout


@pytest.mark.skipif(shutil.which("helm") is None, reason="helm not installed")
def test_the_s3_settings_win_over_the_environment_ones() -> None:
    given = {"PREFIX": "prefix", "REGION": "region", "ENDPOINT_URL": "endpointUrl"}
    given["ADDRESSING_STYLE"] = "addressingStyle"
    old = [f"backend.env.MAJORDOME_ATTACHMENTS_S3_{name}=old" for name in ("BUCKET", *given)]
    new = [f"backend.attachments.s3.{key}=new" for key in ("bucket", *given.values())]

    for settings, expected in ((old, "old"), (old + new, "new")):
        environment = _backend(_render(*settings).stdout)[1]
        for name in ("BUCKET", *given):
            assert environment[f"MAJORDOME_ATTACHMENTS_S3_{name}"] == expected


@pytest.mark.skipif(shutil.which("helm") is None, reason="helm not installed")
def test_a_bucket_named_in_the_environment_keeps_the_keys_beside_it() -> None:
    settings = {"BUCKET": "uploads", "ACCESS_KEY_ID": "example-id", "SECRET_ACCESS_KEY": "example"}
    names = {f"MAJORDOME_ATTACHMENTS_S3_{name}": value for name, value in settings.items()}
    rendered = _render(*(f"backend.env.{name}={value}" for name, value in names.items()))

    config, _ = rendered.stdout.split("kind: Secret", 1)
    assert names.items() <= _backend(rendered.stdout)[1].items()
    assert "SECRET_ACCESS_KEY" not in config, "a key belongs in the Secret"


@pytest.mark.parametrize("name", ["docker-compose.yml", "docker-compose.prod.yml"])
def test_compose_keeps_uploads_on_a_volume_and_passes_the_bucket_settings(name: str) -> None:
    compose = yaml.safe_load((REPO_ROOT / "deploy" / name).read_text())
    backend = compose["services"]["backend"]
    folder = backend["environment"]["MAJORDOME_ATTACHMENTS_DIR"]

    assert f"attachments_data:{folder}" in backend["volumes"]
    assert "attachments_data" in compose["volumes"]
    for setting in ("BUCKET", "ENDPOINT_URL", "ACCESS_KEY_ID", "SECRET_ACCESS_KEY", "PREFIX"):
        variable = f"MAJORDOME_ATTACHMENTS_S3_{setting}"
        assert backend["environment"][variable] == f"${{{variable}:-}}"


@pytest.mark.skipif(shutil.which("helm") is None, reason="helm not installed")
def test_the_wait_for_a_model_provider_can_be_switched_off() -> None:
    rendered = _render("backend.env.MAJORDOME_PROVIDER_WAIT_SECONDS=0")

    assert _backend(rendered.stdout)[1]["MAJORDOME_PROVIDER_WAIT_SECONDS"] == "0"


@pytest.mark.parametrize("name", ["docker-compose.yml", "docker-compose.prod.yml"])
def test_compose_passes_the_wait_for_a_model_provider(name: str) -> None:
    compose = yaml.safe_load((REPO_ROOT / "deploy" / name).read_text())
    environment = compose["services"]["backend"]["environment"]

    assert (
        environment["MAJORDOME_PROVIDER_WAIT_SECONDS"] == "${MAJORDOME_PROVIDER_WAIT_SECONDS:-600}"
    )


@pytest.mark.parametrize("name", ["docker-compose.yml", "docker-compose.prod.yml"])
def test_compose_lets_turn_coordination_be_switched_off(name: str) -> None:
    compose = yaml.safe_load((REPO_ROOT / "deploy" / name).read_text())
    environment = compose["services"]["backend"]["environment"]

    assert environment["MAJORDOME_CLUSTER_COORDINATION"] == "${MAJORDOME_CLUSTER_COORDINATION:-on}"


@pytest.mark.parametrize("name", ["docker-compose.yml", "docker-compose.prod.yml"])
def test_compose_passes_the_size_of_the_database_pools(name: str) -> None:
    compose = yaml.safe_load((REPO_ROOT / "deploy" / name).read_text())
    environment = compose["services"]["backend"]["environment"]
    for variable in ("POOL_SIZE", "MAX_OVERFLOW", "COMMAND_TIMEOUT_SECONDS"):
        assert environment[f"MAJORDOME_DB_{variable}"].startswith(f"${{MAJORDOME_DB_{variable}:-")


@pytest.mark.skipif(shutil.which("helm") is None, reason="helm not installed")
def test_a_new_chart_version_leaves_the_database_claim_template_alone(tmp_path: Path) -> None:
    """Kubernetes rejects ``helm upgrade`` when a StatefulSet's claim template changes."""

    def claim_templates(version: str) -> list[dict[str, Any]]:
        chart = tmp_path / version
        shutil.copytree(REPO_ROOT / "deploy/helm/platform", chart)
        manifest = yaml.safe_load((chart / "Chart.yaml").read_text())
        manifest.update(version=version, appVersion=version)
        (chart / "Chart.yaml").write_text(yaml.safe_dump(manifest))
        command = ["helm", "template", "t", str(chart), "-f", str(chart / "ci/values.yaml")]
        command += ["--set", "postgresql.enabled=true"]
        command += ["--show-only", "templates/postgres.yaml"]
        rendered = subprocess.run(command, capture_output=True, text=True, check=True)
        documents = [d for d in yaml.safe_load_all(rendered.stdout) if d]
        (statefulset,) = [d for d in documents if d["kind"] == "StatefulSet"]
        return statefulset["spec"]["volumeClaimTemplates"]

    assert claim_templates("1.0.0") == claim_templates("2.0.0")


@pytest.mark.skipif(shutil.which("helm") is None, reason="helm not installed")
@pytest.mark.parametrize(
    ("written", "expected"),
    [
        (None, "10.0.0.0/8,172.16.0.0/12,192.168.0.0/16"),
        ('""', None),
        ("10.9.0.0/24", "10.9.0.0/24"),
    ],
)
def test_the_trusted_proxies_reach_the_api(
    tmp_path: Path, written: str | None, expected: str | None
) -> None:
    values = tmp_path / "values.yaml"
    values.write_text(
        "" if written is None else f"backend:\n  env:\n    MAJORDOME_TRUSTED_PROXIES: {written}\n"
    )
    chart = "deploy/helm/platform"
    command = ["helm", "template", "t", chart, "-f", f"{chart}/ci/values.yaml", "-f", str(values)]
    command += ["--show-only", "templates/configmap.yaml"]
    rendered = subprocess.run(command, cwd=REPO_ROOT, capture_output=True, text=True, check=True)
    assert yaml.safe_load(rendered.stdout)["data"].get("MAJORDOME_TRUSTED_PROXIES") == expected


@pytest.mark.parametrize("compose", ["docker-compose.yml", "docker-compose.prod.yml"])
def test_the_compose_files_trust_their_gateway_unless_told_not_to(compose: str) -> None:
    services = yaml.safe_load((REPO_ROOT / "deploy" / compose).read_text())["services"]
    # ``-`` and not ``:-``: a variable set to nothing switches the trust off.
    assert services["backend"]["environment"]["MAJORDOME_TRUSTED_PROXIES"].startswith(
        "${MAJORDOME_TRUSTED_PROXIES-10.0.0.0/8,"
    )


@pytest.mark.skipif(shutil.which("helm") is None, reason="helm not installed")
@pytest.mark.parametrize(("written", "expected"), [(None, "false"), ("true", "true")])
def test_the_web_apps_forwarded_address_switch_reaches_it(
    tmp_path: Path, written: str | None, expected: str
) -> None:
    values = tmp_path / "values.yaml"
    values.write_text("" if written is None else f"frontend:\n  trustForwardedFor: {written}\n")
    chart = "deploy/helm/platform"
    command = ["helm", "template", "t", chart, "-f", f"{chart}/ci/values.yaml", "-f", str(values)]
    command += ["--show-only", "templates/frontend/deployment.yaml"]
    rendered = subprocess.run(command, cwd=REPO_ROOT, capture_output=True, text=True, check=True)
    spec = yaml.safe_load(rendered.stdout)["spec"]["template"]["spec"]
    env = {entry["name"]: entry.get("value") for entry in spec["containers"][0]["env"]}
    assert env["MAJORDOME_WEB_TRUST_FORWARDED_FOR"] == expected


@pytest.mark.parametrize("compose", ["docker-compose.yml", "docker-compose.prod.yml"])
def test_the_compose_files_hand_the_web_app_its_forwarded_address_switch(compose: str) -> None:
    services = yaml.safe_load((REPO_ROOT / "deploy" / compose).read_text())["services"]
    assert services["frontend"]["environment"]["MAJORDOME_WEB_TRUST_FORWARDED_FOR"] == (
        "${MAJORDOME_WEB_TRUST_FORWARDED_FOR:-false}"
    )
