"""What the workspace backup job of the Helm chart does, run as the cluster would run it."""

from __future__ import annotations

import shutil
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from tests.chart import NEEDS_HELM, named, render

# The busybox of the job's image, without its kubectl.
SHELL_IMAGE = "alpine:3.20"

# A `kubectl` that answers from two files and notes what it is asked to delete.
STUB = r"""#!/bin/sh
case "$*" in
    *"get pvc"*"!majordome.fly/restoring"*) cat /tmp/state/claims ;;
    *"get pvc"*) tr ' ' '\n' < /tmp/state/claims ;;
    *"apply -f -"*) cat >/dev/null ;;
    *" wait "*) test ! -e /tmp/state/unready ;;
    *"get volumesnapshot -l majordome/backup-of="*)
        of=${*#*backup-of=}; of=${of%% *}
        awk -v of="$of" '$2 == of { print $1, ($4 == "" ? "true" : $4) }' /tmp/state/snapshots ;;
    *"get volumesnapshot"*) cat /tmp/state/snapshots ;;
    *delete*) shift 3; printf '%s\n' "$@" >> /tmp/state/deleted ;;
esac
"""


def _taken(days_ago: int) -> str:
    return (datetime.now(UTC) - timedelta(days=days_ago)).strftime("%Y-%m-%dT%H:%M:%SZ")


def _job(tmp_path: Path, **backup: Any) -> dict[str, Any]:
    documents = render(
        tmp_path, {"sandbox": {"snapshots": {"backup": {"enabled": True, **backup}}}}
    )
    spec = named(documents, "CronJob", "t-majordome-workspace-backup")["spec"]
    return spec["jobTemplate"]["spec"]["template"]["spec"]["containers"][0]


def _deleted(tmp_path: Path, stub: str = STUB, **backup: Any) -> list[str]:
    """One run over a live session with three backups and a deleted one with two."""
    container = _job(tmp_path, **backup)
    if shutil.which("docker") is None:
        pytest.skip("needs Docker")
    snapshots = "".join(
        f"{name} {of} {_taken(age)}\n"
        for name, of, age in (
            ("live-oldest", "pvc-live", 90),
            ("live-older", "pvc-live", 60),
            ("live-newest", "pvc-live", 0),
            ("gone-old", "pvc-gone", 45),
            ("gone-recent", "pvc-gone", 3),
        )
    )
    files = {
        "claims": "pvc-live pvc-live\n",
        "snapshots": snapshots,
        "kubectl": stub,
        "deleted": "",
    }
    program = "mkdir /tmp/state\n"
    for name, content in files.items():
        program += f"cat > /tmp/state/{name} <<'END_OF_FILE'\n{content}END_OF_FILE\n"
    program += "chmod 755 /tmp/state/kubectl\nPATH=/tmp/state:$PATH\n"
    # Not "|| exit 1": it would switch off the pod's "-e" inside the parentheses.
    program += f"(\n{container['args'][0]}\n) >&2\ncat /tmp/state/deleted\n"
    # As the pod runs it: an unprivileged user, and nothing but /tmp to write to.
    command = [
        "docker",
        "run",
        "--rm",
        "-i",
        "--user",
        "1001",
        "--read-only",
        "--tmpfs",
        "/tmp:exec",
    ]
    for variable in container["env"]:
        command += ["-e", f"{variable['name']}={variable['value']}"]
    command += [SHELL_IMAGE, *container["command"], 'eval "$(cat)"']
    ran = subprocess.run(
        command, input=program, capture_output=True, text=True, check=False, timeout=120
    )
    if ran.returncode == 125:
        pytest.skip(f"Docker cannot run {SHELL_IMAGE}: {ran.stderr}")
    assert ran.returncode == 0, ran.stderr
    return sorted(ran.stdout.split())


@NEEDS_HELM
@pytest.mark.parametrize("given", [{}, {"orphanDays": None}], ids=["new", "reused 0.20.0 values"])
def test_a_session_without_a_workspace_keeps_its_backups(
    tmp_path: Path, given: dict[str, Any]
) -> None:
    # A released workspace looks like a deleted one from here, and these may be its only copy.
    assert _deleted(tmp_path, keep=2, **given) == ["volumesnapshot/live-oldest"]


@NEEDS_HELM
def test_backups_without_a_workspace_go_once_old_where_asked(tmp_path: Path) -> None:
    deleted = _deleted(tmp_path, keep=2, orphanDays=30)

    assert deleted == ["volumesnapshot/gone-old", "volumesnapshot/live-oldest"]


@NEEDS_HELM
def test_a_cluster_that_refuses_the_list_fails_the_job(tmp_path: Path) -> None:
    with pytest.raises(AssertionError, match="forbidden"):
        _deleted(tmp_path, stub="#!/bin/sh\necho forbidden >&2\nexit 1\n")


@NEEDS_HELM
@pytest.mark.parametrize("written", [None, "bitnami/kubectl:1.31"])
def test_the_job_runs_an_image_that_exists(tmp_path: Path, written: str | None) -> None:
    # The former default is gone from its registry, and "helm upgrade --reuse-values" keeps it.
    given = {"image": written} if written else {}

    assert _job(tmp_path, **given)["image"] == "alpine/kubectl:1.35.4"


@NEEDS_HELM
def test_unready_snapshots_replace_no_backup_and_fail_the_job(tmp_path: Path) -> None:
    # Last night's and tonight's never became ready: the good ones behind them are the backups.
    stub = STUB.replace(
        '*" wait "*) test ! -e /tmp/state/unready ;;',
        "*\" wait \"*) printf '%s pvc-live %s false\\n' live-stuck 2099-01-01 "
        ">> /tmp/state/snapshots; exit 1 ;;",
    ).replace(
        "*delete*) shift 3; printf '%s\\n' \"$@\" >>",
        "*delete*) shift 3; printf 'deleted:%s\\n' \"$@\" >&2; printf '%s\\n' \"$@\" >>",
    )

    with pytest.raises(AssertionError) as failed:
        _deleted(tmp_path, stub=stub, keep=2)

    assert "did not become ready" in str(failed.value)
    assert "deleted:volumesnapshot/live-oldest" in str(failed.value)
    assert "deleted:volumesnapshot/live-older" not in str(failed.value)
