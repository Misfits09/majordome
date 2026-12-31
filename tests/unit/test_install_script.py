"""``deploy/install.sh`` updating an installation: what it runs, in which order, and what it leaves
when a step fails. Docker and the network are stand-ins; ``scripts/ci/smoke_quickstart.sh`` runs the
same script on real ones."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest
import yaml

DEPLOY = Path(__file__).resolve().parents[2] / "deploy"

FAKE_DOCKER = """#!/bin/sh
echo "$*" >>"$CALLS"
case "$*" in
    "compose version --short") echo 2.30.0 ;;
    "info --format {{.LoggingDriver}}") echo "${LOG_DRIVER:-json-file}" ;;
    *pg_dump*) [ -z "${DUMP_FAILS:-}" ] || exit 1; echo dumped ;;
    *finish_restore.py*) [ -z "${CHECK_FAILS:-}" ] || exit 1 ;;
esac
"""
# Hands over the files of this checkout whatever the address, and says which one was asked.
FAKE_CURL = """#!/bin/sh
echo "curl $*" >>"$CALLS"
case "$*" in
    *releases/latest*) printf 'https://github.com/Misfits09/majordome/releases/tag/v7.8.9' ;;
    *) for last; do :; done; cp "$DEPLOY/docker-compose.prod.yml" "$last" ;;
esac
"""
BEFORE = "services:\n  backend:\n    environment:\n      LOG_LEVEL: ${LOG_LEVEL:-INFO}\n"


class Installation:
    def __init__(self, root: Path) -> None:
        self.root, self.folder = root, root / "majordome"
        self.calls_file = root / "calls"
        tools = root / "bin"
        tools.mkdir()
        for name, script in (("docker", FAKE_DOCKER), ("curl", FAKE_CURL)):
            (tools / name).write_text(script)
            (tools / name).chmod(0o755)
        self.folder.mkdir()
        (self.folder / "docker-compose.yml").write_text(BEFORE)
        (self.folder / ".mode").write_text("server\n")
        self.settings("MAJORDOME_DOMAIN='agents.example.com'\n")

    def settings(self, text: str) -> None:
        (self.folder / ".env").write_text(text)

    def run(self, *arguments: str, **env: str) -> subprocess.CompletedProcess[str]:
        self.calls_file.write_text("")
        return subprocess.run(
            ["sh", "-s", "--", *arguments],
            cwd=self.root,
            input=(DEPLOY / "install.sh").read_text(),
            env={
                "PATH": f"{self.root / 'bin'}:{os.environ['PATH']}",
                "CALLS": str(self.calls_file),
                "DEPLOY": str(DEPLOY),
                **env,
            },
            capture_output=True,
            text=True,
            start_new_session=True,
        )

    def call(self, fragment: str) -> int:
        """When it ran, or -1."""
        calls = self.calls_file.read_text().splitlines()
        return next((n for n, call in enumerate(calls) if fragment in call), -1)

    def dumps(self) -> list[Path]:
        return sorted((self.folder / "backups").glob("*"))


@pytest.fixture
def installation(tmp_path: Path) -> Installation:
    return Installation(tmp_path)


def test_an_update_takes_the_latest_release_and_saves_the_database_first(
    installation: Installation,
) -> None:
    done = installation.run("server")

    assert done.returncode == 0, done.stderr
    assert installation.call("/v7.8.9/deploy/docker-compose.prod.yml") >= 0
    assert installation.call("master") == -1
    started = installation.calls_file.read_text().splitlines().index("compose up -d --wait")
    assert 0 <= installation.call("pg_dump") < started
    (dump,) = installation.dumps()
    assert dump.suffix == ".dump" and dump.read_text() == "dumped\n"
    assert dump.stat().st_mode & 0o077 == 0, "it holds everybody's conversations"


@pytest.mark.parametrize("line", ["MAJORDOME_VERSION=0.21.3", "MAJORDOME_VERSION='0.21.3'"])
def test_an_installation_that_stays_on_a_release_gets_that_releases_file(
    installation: Installation, line: str
) -> None:
    installation.settings(f"MAJORDOME_DOMAIN='agents.example.com'\n{line}\n")
    assert installation.run("server").returncode == 0
    assert installation.call("/v0.21.3/deploy/") >= 0


def test_nothing_is_updated_when_the_database_cannot_be_saved(installation: Installation) -> None:
    done = installation.run("server", DUMP_FAILS="1")

    assert done.returncode != 0 and "nothing was updated" in done.stderr
    assert (installation.folder / "docker-compose.yml").read_text() == BEFORE
    assert not installation.dumps(), "half a dump looks like a backup"
    assert "compose up -d --wait" not in installation.calls_file.read_text().splitlines()

    assert installation.run("server", DUMP_FAILS="1", MAJORDOME_SKIP_BACKUP="true").returncode == 0


def test_an_update_names_the_settings_that_start_to_count(installation: Installation) -> None:
    installation.settings(
        "LOG_LEVEL=DEBUG\nGOOGLE_ALLOWED_DOMAIN=example.com\nGITLAB_TOKEN='invented'\n"
        "MATTERMOST_URL=\n# SLACK_DM_POLICY=open\nMAJORDOME_DEV_LOGIN=true\n"
    )
    said = installation.run("server").stdout
    assert " GITLAB_TOKEN GOOGLE_ALLOWED_DOMAIN\n" in said and "invented" not in said

    assert "take effect" not in installation.run("server").stdout, "said again at every update"


def test_an_update_leaves_the_logs_where_the_machine_sends_them(
    installation: Installation,
) -> None:
    def bounded() -> list[str]:
        file = yaml.safe_load((installation.folder / "docker-compose.yml").read_text())
        return [name for name, service in file["services"].items() if "logging" in service]

    assert installation.run("server").returncode == 0
    assert {"backend", "postgres"} <= set(bounded())

    done = installation.run("server", LOG_DRIVER="journald")
    assert done.returncode == 0 and "journald" in done.stdout
    assert not bounded(), "json-file would take the logs away from journald"


def test_a_restore_that_does_not_check_out_changes_nothing(installation: Installation) -> None:
    (installation.root / "saved.dump").write_text("dumped")

    done = installation.run("restore", "saved.dump", CHECK_FAILS="1")
    assert done.returncode != 0 and "Nothing was changed" in done.stderr
    assert installation.call("DROP DATABASE majordome_restored_") >= 0
    assert installation.call("RENAME") == -1 and installation.call("stop backend") == -1

    assert installation.run("restore", "saved.dump").returncode == 0
    swap = installation.call("RENAME")
    assert installation.call("finish_restore.py") < installation.call("stop backend") < swap
    assert installation.call("DROP DATABASE") == -1, "the database before it is kept"
