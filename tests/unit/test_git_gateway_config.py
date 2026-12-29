"""The git configuration a sandbox gets sends a repository's address through the gateway, as
real git resolves it."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
from api.services.git_gateway_env import sandbox_git_config


@pytest.mark.parametrize(
    ("written", "rewritten"),
    [
        ("https://git.acme.test:8443/team/app.git", "gitlab/team/app.git"),
        ("git@git.acme.test:team/app.git", "gitlab/team/app.git"),
        ("https://ghe.acme.test:8443/acme/app.git", "acme/app.git"),
    ],
)
def test_a_forge_on_its_own_port_is_cloned_through_the_gateway(
    tmp_path: Path, written: str, rewritten: str
) -> None:
    config = tmp_path / "gateway.conf"
    config.write_text(
        sandbox_git_config(
            "invented-capability",
            "https://ghe.acme.test:8443/api/v3",
            {"gitlab": "https://git.acme.test:8443"},
        )
    )

    resolved = subprocess.run(
        ["git", "ls-remote", "--get-url", written],
        env={"PATH": "/usr/bin:/bin", "GIT_CONFIG_GLOBAL": str(config), "HOME": str(tmp_path)},
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()

    assert resolved.startswith("http") and resolved.endswith(f"/{rewritten}")
    assert "acme.test" not in resolved
