"""Sandbox git setup is per-turn-safe, idempotent and keeps every GitHub credential out.

The sandbox reaches GitHub through the platform's git gateway. At the start of every turn its
gateway file is rewritten with a fresh capability (replaced, never appended), the capability never
appears in a command line, and the sandbox never receives a GitHub token in any credential mode.
"""

from __future__ import annotations

import pytest
from api.auth import git_gateway_token
from api.services.git_credentials import GitCredentialBundle, inject_git_credentials_into_sandbox
from sandbox_driver.fake_driver import FakeSandboxDriver

from specifications.interfaces.sandbox import ExecResult
from tests.support.git_gateway import capability_in, gateway_writes
from tests.support.sandbox import running

ORG, USER = "o", "u"


def _driver() -> FakeSandboxDriver:
    driver = FakeSandboxDriver()
    driver.script_command("git config", ExecResult(0, "", "", 0))
    return running(driver, "sess")


def _bundle(token: str | None) -> GitCredentialBundle:
    return GitCredentialBundle(
        token=token,
        mode="app" if token else "public",
        author_name="Majordome Bot",
        author_email="bot@majordome.internal",
    )


async def _inject(driver: FakeSandboxDriver, bundle: GitCredentialBundle) -> None:
    await inject_git_credentials_into_sandbox(
        driver, "sess", bundle, org_id=ORG, user_id=USER, api_url="https://api.github.com"
    )


def _capability(driver: FakeSandboxDriver) -> str:
    return capability_in(gateway_writes(driver, "sess")[-1])


def _setup_scripts(driver: FakeSandboxDriver) -> list[str]:
    return [c for _, c in driver.exec_calls if "user.name" in c]


@pytest.mark.asyncio
async def test_reinjection_replaces_the_capability_instead_of_accumulating(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    driver = _driver()
    monkeypatch.setattr(git_gateway_token.time, "time", lambda: 1_000_000.0)
    await _inject(driver, _bundle("ghs_first"))
    first = _capability(driver)
    monkeypatch.setattr(git_gateway_token.time, "time", lambda: 1_000_600.0)
    await _inject(driver, _bundle("ghs_second"))

    assert _capability(driver) != first, "a fresh capability every turn"
    # The whole file is replaced: one capability header, never one per turn.
    assert gateway_writes(driver, "sess")[-1].count("X-Majordome-Git-Capability") == 1
    # The setup script is identical both times: nothing credential-dependent is in it.
    first_setup, second_setup = _setup_scripts(driver)
    assert first_setup == second_setup


@pytest.mark.asyncio
async def test_no_credential_is_ever_written_into_the_sandbox() -> None:
    driver = _driver()
    await _inject(driver, _bundle("ghs_token"))

    commands = "".join(c for _, c in driver.exec_calls)
    env = driver.merged_env("sess", None)
    assert "ghs_token" not in commands + str(env) + gateway_writes(driver, "sess")[-1]
    assert _capability(driver) not in commands + str(env), "only in the gateway file"
    assert ">> " not in commands and "> /root/.git-credentials" not in commands


@pytest.mark.asyncio
async def test_legacy_credentials_are_cleared() -> None:
    driver = _driver()
    await _inject(driver, _bundle(None))

    (script,) = _setup_scripts(driver)
    assert "--unset-all credential.helper" in script
    # Secrets earlier versions persisted on long-lived volumes are removed.
    assert "sed -i '/^export GITHUB_TOKEN=/d;/^export GH_TOKEN=/d'" in script
    assert "/etc/environment" in script and ".git-credentials" in script
