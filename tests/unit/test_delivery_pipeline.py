"""What the workflows must keep: pinned code, narrow permissions, tags nobody can take over."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml

from scripts.generate_sbom import build_sbom

ROOT = Path(__file__).resolve().parents[2]
WORKFLOWS = sorted((ROOT / ".github/workflows").glob("*.yml"))
ACTIONS = sorted((ROOT / ".github/actions").glob("*/action.yml"))
DOCKERFILES = sorted((ROOT / "deploy/docker").glob("Dockerfile.*"))
# A download handed straight to a shell, with or without variables set for that shell.
PIPED_INSTALLER = re.compile(r"\b(curl|wget)\b[^\n]*\|\s*(\w+=\S+\s+)*(sudo\s+)?(ba)?sh\b")


def _load(path: Path) -> dict[Any, Any]:
    loaded: dict[Any, Any] = yaml.safe_load(path.read_text())
    return loaded


def test_every_action_is_a_commit_with_its_version_beside_it() -> None:
    """A tag can be moved to other code; a commit cannot. The comment lets Dependabot move it."""
    unpinned = [
        f"{path.relative_to(ROOT)}: {line.strip()}"
        for path in WORKFLOWS + ACTIONS
        for line in path.read_text().splitlines()
        if (used := re.match(r"\s*(-\s+)?uses:\s+(\S+)(.*)", line))
        and not used[2].startswith("./")
        and not (re.search(r"@[0-9a-f]{40}$", used[2]) and re.match(r"\s+# v\d+\.\d+", used[3]))
    ]
    assert not unpinned, unpinned


def test_no_workflow_or_image_runs_a_downloaded_script() -> None:
    piped = [
        f"{path.relative_to(ROOT)}: {found[0]}"
        for path in WORKFLOWS + ACTIONS + DOCKERFILES
        # A continued line is one command.
        for found in PIPED_INSTALLER.finditer(path.read_text().replace("\\\n", " "))
    ]
    assert not piped, piped


def test_only_the_job_that_publishes_may_write() -> None:
    for path in WORKFLOWS:
        workflow = _load(path)
        writable = {k for k, v in workflow["permissions"].items() if v == "write"}
        assert not writable, f"{path.name} lets every job write {writable}"


def test_every_job_has_a_timeout() -> None:
    for path in WORKFLOWS:
        for name, job in _load(path)["jobs"].items():
            assert "uses" in job or job.get("timeout-minutes"), f"{path.name}: {name}"


@pytest.mark.parametrize(
    "tag",
    ["latest", "0.20.0", "v1", "1.2", "0.21.0-rc.1", "artifacthub.io", "dev\nlatest", "a b", "-x"],
)
def test_a_development_build_cannot_take_a_release_tag(tag: str) -> None:
    checked = subprocess.run(
        [str(ROOT / "scripts/ci/check_dev_tag.sh"), tag], capture_output=True, text=True
    )
    assert checked.returncode != 0 and not checked.stdout


@pytest.mark.parametrize("tag", ["dev", "dev-21102026-1036", "pr-42", "0.20.0x", "my_branch.1"])
def test_a_development_build_keeps_its_own_tags(tag: str) -> None:
    checked = subprocess.run(
        [str(ROOT / "scripts/ci/check_dev_tag.sh"), tag], capture_output=True, text=True
    )
    assert checked.returncode == 0 and checked.stdout == f"{tag}\n"


def test_a_download_that_is_not_the_released_file_is_not_installed(tmp_path: Path) -> None:
    fake = tmp_path / "bin/curl"
    fake.parent.mkdir()
    fake.write_text(
        '#!/bin/sh\nwhile [ "$1" != -o ]; do shift; done\necho "#!/bin/sh\\ntouch ran" > "$2"\n'
    )
    fake.chmod(0o755)
    installed = tmp_path / "installed"
    result = subprocess.run(
        [str(ROOT / "scripts/ci/install_tool.sh"), "k3d", str(installed)],
        env={**os.environ, "PATH": f"{fake.parent}:{os.environ['PATH']}"},
        capture_output=True,
        text=True,
    )
    assert result.returncode != 0
    assert not (installed / "k3d").exists()


def test_every_image_is_built_from_a_digest() -> None:
    """The same Dockerfile gives the same base, whoever moves the tag."""
    loose = []
    for path in DOCKERFILES:
        stages: set[str] = set()
        for line in path.read_text().splitlines():
            if not (
                found := re.match(
                    r"(?:FROM|# syntax=|COPY --from=)\s*(\S+)(?:\s+AS\s+(\S+))?", line
                )
            ):
                continue
            image, stage = found[1], found[2]
            if "@sha256:" not in image and image not in stages and image != "${BASE_IMAGE}":
                loose.append(f"{path.name}: {line}")
            if stage:
                stages.add(stage)
    assert not loose, loose


def test_the_bill_of_materials_names_what_the_images_download_themselves() -> None:
    components = build_sbom(None)["components"]
    tools = {
        c["name"]: {p["name"] for p in c["properties"]}
        for c in components
        if c["purl"].startswith("pkg:generic/")
    }
    for name in ("claude-code", "codex", "go", "rustup"):
        assert {"majordome:sha256:amd64", "majordome:sha256:arm64"} <= tools[name], name
    assert {"rust", "uv", "pnpm", "playwright-core"} <= set(tools)
    debian = next(c for c in components if c["name"] == "debian:bookworm-slim")
    assert debian["version"] == "bookworm-slim" and len(debian["hashes"][0]["content"]) == 64


REQUIRED_CHECKS = {
    "Backend Lint, Type-Check & Tests",
    "Frontend Lint, Type-Check, Build & E2E",
    "Documentation Validation",
    "Helm & Docker Compose Validation",
}


def test_no_ci_job_can_fail_without_failing_a_required_check() -> None:
    jobs = _load(ROOT / ".github/workflows/ci.yml")["jobs"]
    required = {key for key, job in jobs.items() if job["name"] in REQUIRED_CHECKS}
    assert {jobs[key]["name"] for key in required} == REQUIRED_CHECKS
    held, todo = set(required), list(required)
    while todo:
        needs = jobs[todo.pop()].get("needs", [])
        for need in [needs] if isinstance(needs, str) else needs:
            if need not in held:
                held.add(need)
                todo.append(need)
    assert set(jobs) == held
    for key in required:
        if "needs" in jobs[key]:
            # A job whose need failed is skipped, and a skipped required check counts as passed.
            assert jobs[key]["if"] == "${{ always() }}"
            direct = set(jobs[key]["needs"])
            conditional = {n for n in direct if "needs.changes" in str(jobs[n].get("if"))}
            assert not conditional or "changes" in direct, key


def _run(event: str, status: str, conclusion: str = "") -> dict[str, str]:
    return {"event": event, "status": status, "conclusion": conclusion, "url": "https://ci/1"}


@pytest.mark.parametrize(
    ("answers", "released", "said"),
    [
        ([[_run("push", "completed", "success")]], True, ""),
        # The merge commit's run is still going when its tag is pushed, or not listed yet.
        ([[], [_run("push", "in_progress")], [_run("push", "completed", "success")]], True, ""),
        ([[_run("push", "completed", "failure")]], False, "did not pass"),
        ([[_run("push", "completed", "cancelled")]], False, "did not pass"),
        # A pull request's run skips jobs, so it does not count.
        ([[_run("pull_request", "completed", "success")]], False, "never ran"),
        ([[_run("push", "in_progress")]], False, "had not passed"),
        (["error"], False, "had not passed"),
    ],
)
def test_a_release_needs_a_passed_ci_run_of_its_commit(
    tmp_path: Path, answers: list[Any], released: bool, said: str
) -> None:
    for number, answer in enumerate(answers):
        (tmp_path / f"{number}.json").write_text(json.dumps(answer))
    fake = tmp_path / "gh"
    # Each call gets the next answer, and the last one from then on.
    fake.write_text(
        f"""#!/bin/sh
cd "{tmp_path}"
n=$(cat calls 2>/dev/null || echo 0)
echo $((n + 1)) > calls
[ -f "$n.json" ] || n={len(answers) - 1}
grep -q '"error"' "$n.json" && exit 1
cat "$n.json"
"""
    )
    fake.chmod(0o755)
    result = subprocess.run(
        [
            sys.executable,
            str(ROOT / "scripts/ci/require_green_ci.py"),
            "--repo",
            "o/r",
            "--sha",
            "abc",
            "--interval",
            "0.05",
            "--appear",
            "0.6",
            "--timeout",
            "2",
        ],
        env={**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}"},
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert (result.returncode == 0) is released, result.stderr
    assert said in result.stderr


def test_code_a_test_runs_in_another_process_is_measured(tmp_path: Path) -> None:
    """The runner's supervisor only ever runs in a child process, started from another folder."""
    (tmp_path / "pyproject.toml").write_text((ROOT / "pyproject.toml").read_text())
    (tmp_path / "packages").mkdir()
    (tmp_path / "packages/probe.py").write_text("def run() -> None:\n    print('ran')\n")
    (tmp_path / "elsewhere").mkdir()
    (tmp_path / "main.py").write_text(
        "import subprocess, sys\n"
        "subprocess.run([sys.executable, '-c', 'import probe; probe.run()'],"
        " cwd='elsewhere', check=True)\n"
    )
    env = {k: v for k, v in os.environ.items() if not k.startswith("COVERAGE")}
    env |= {"COVERAGE_FILE": "data/core", "PYTHONPATH": str(tmp_path / "packages")}
    (tmp_path / "data").mkdir()
    for command in (["run", "main.py"], ["json", "-o", "coverage.json"]):
        subprocess.run(
            [sys.executable, "-m", "coverage", *command], cwd=tmp_path, env=env, check=True
        )

    report = json.loads((tmp_path / "coverage.json").read_text())["files"]
    assert 2 in report["packages/probe.py"]["executed_lines"]


def test_a_refused_chart_push_says_why(tmp_path: Path) -> None:
    steps = _load(ROOT / ".github/workflows/release.yml")["jobs"]
    [script] = [
        step["run"]
        for job in steps.values()
        for step in job.get("steps", [])
        if step.get("name") == "Package and push the chart"
    ]
    helm = tmp_path / "helm"
    helm.write_text('#!/bin/sh\n[ "$1" != push ] || { echo "denied: not yours" >&2; exit 1; }\n')
    helm.chmod(0o755)

    pushed = subprocess.run(
        ["bash", "-e", "-c", re.sub(r"\$\{\{[^}]*\}\}", "someone", script)],
        cwd=tmp_path,
        env=os.environ
        | {"PATH": f"{tmp_path}:{os.environ['PATH']}", "GITHUB_OUTPUT": str(tmp_path / "out")}
        | {"VERSION": "0.0.0", "OWNER": "nobody", "REGISTRY_TOKEN": "invented-token"},
        capture_output=True,
        text=True,
    )

    assert pushed.returncode != 0
    assert "denied: not yours" in pushed.stdout


def test_a_live_test_that_skips_itself_fails_the_job_that_must_run_it(tmp_path: Path) -> None:
    (tmp_path / "test_live.py").write_text(
        "import pytest\n"
        "def test_without_its_image(): pytest.skip('needs the devbox image')\n"
        "def test_for_a_cluster(): pytest.skip('set MAJORDOME_K8S_LIVE=1')\n"
    )
    (tmp_path / "test_module.py").write_text(
        "import pytest\npytest.skip('no Docker', allow_module_level=True)\n"
    )
    ran = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-p",
            "tests.no_skips",
            "-q",
            "-c",
            os.devnull,
            "--rootdir",
            str(tmp_path),
            str(tmp_path),
            "--continue-on-collection-errors",
        ],
        env={**os.environ, "PYTHONPATH": str(ROOT)},
        capture_output=True,
        text=True,
        cwd=tmp_path,
        timeout=120,
    )
    assert ran.returncode != 0
    assert "1 failed, 1 skipped, 1 error" in ran.stdout, ran.stdout


def test_ci_runs_every_folder_of_tests() -> None:
    commands = (ROOT / ".github/workflows/ci.yml").read_text()
    run = {f for line in commands.splitlines() if "pytest " in line for f in line.split()}
    folders = {
        f"tests/{child.name}"
        for child in (ROOT / "tests").iterdir()
        if child.is_dir() and any(child.glob("test_*.py"))
    }
    assert folders <= run, folders - run


def test_a_change_with_a_function_no_test_runs_is_refused(tmp_path: Path) -> None:
    module = tmp_path / "packages/p/src/p/sums.py"
    module.parent.mkdir(parents=True)
    (tmp_path / ".coveragerc").write_text(
        "[run]\nrelative_files = true\nsource = packages/p/src/p\n"
    )
    function = "def {name}(numbers):{pragma}\n    total = 0\n    for n in numbers:\n        total += n\n    return total\n"
    git = ["git", "-c", "user.name=t", "-c", "user.email=t@invalid", "-c", "commit.gpgsign=false"]

    def commit(source: str) -> None:
        module.write_text(source)
        subprocess.run([*git, "add", "-A"], cwd=tmp_path, check=True)
        subprocess.run([*git, "commit", "-qm", "c"], cwd=tmp_path, check=True)

    def refused(source: str) -> str:
        commit(source)
        (tmp_path / "use.py").write_text(
            "import sys\nsys.path.insert(0, 'packages/p/src')\nfrom p.sums import used\nused([1])\n"
        )
        (module.parent / "__init__.py").touch()
        # Its own data: under CI's coverage run, the outer one's file is in the environment.
        env = {k: v for k, v in os.environ.items() if not k.startswith("COVERAGE_")}
        for command in (["run", "use.py"], ["json", "-q"]):
            subprocess.run(
                [sys.executable, "-m", "coverage", *command], cwd=tmp_path, env=env, check=True
            )
        checked = subprocess.run(
            [
                sys.executable,
                str(ROOT / "scripts/ci/check_changed_coverage.py"),
                "--base",
                "HEAD~1",
                "--report",
                "coverage.json",
            ],
            cwd=tmp_path,
            capture_output=True,
            text=True,
        )
        assert bool(checked.returncode) == ("never ran" in checked.stderr), checked.stderr
        return checked.stderr

    subprocess.run([*git, "init", "-q"], cwd=tmp_path, check=True)
    commit("")
    said = refused(
        function.format(name="used", pragma="") + function.format(name="untested", pragma="")
    )
    assert "untested" in said and " used" not in said
    excluded = function.format(name="live_only", pragma="  # pragma: no cover")
    assert not refused(function.format(name="used", pragma="") + excluded)
