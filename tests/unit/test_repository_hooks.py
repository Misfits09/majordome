"""Preparing git in a sandbox leaves the repositories' own hooks working."""

from __future__ import annotations

import pathlib

import pytest
from api.services.git_credentials import GitCredentialBundle, inject_git_credentials_into_sandbox

from tests.support.local_git_driver import LocalGitDriver

EARLIER_GUARD = (
    'mkdir -p "$HOME/.majordome/hooks" && echo "exit 1" > "$HOME/.majordome/hooks/pre-push" && '
    'chmod +x "$HOME/.majordome/hooks/pre-push" && '
    'git config --global core.hooksPath "$HOME/.majordome/hooks"'
)


@pytest.mark.parametrize(
    "found, left",
    [
        (EARLIER_GUARD, ""),  # a sandbox prepared by an earlier version
        ("git config --global core.hooksPath /opt/team-hooks", "/opt/team-hooks"),
        ("true", ""),
    ],
)
async def test_a_repositorys_hooks_run_and_a_hook_manager_can_install_them(
    tmp_path: pathlib.Path, found: str, left: str
) -> None:
    work = tmp_path / "work"
    work.mkdir()
    driver = LocalGitDriver(work, tmp_path / "shim")
    assert (await driver.exec_command("s1", "git init -q")).exit_code == 0
    assert (await driver.exec_command("s1", found)).exit_code == 0
    bundle = GitCredentialBundle(None, "public", "Bot", "bot@example.org")

    await inject_git_credentials_into_sandbox(
        driver,  # type: ignore[arg-type]
        "s1",
        bundle,
        org_id="o",
        user_id="u",
        api_url="https://api.github.com",
    )

    # What `pre-commit install` reads before it accepts to install.
    configured = await driver.exec_command("s1", "git config --get core.hooksPath")
    assert configured.stdout.strip() == left
    if left:
        return
    hook = work / ".git" / "hooks" / "pre-commit"
    hook.parent.mkdir(exist_ok=True)
    hook.write_text("#!/bin/sh\necho 'lint: unused import' >&2\nexit 1\n")
    hook.chmod(0o755)
    commit = await driver.exec_command("s1", "echo x > a && git add a && git commit -m a")
    assert commit.exit_code != 0 and "unused import" in commit.stderr
