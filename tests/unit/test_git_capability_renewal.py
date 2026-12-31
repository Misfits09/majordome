"""The sandbox's git gateway capability outlives a turn that outlives its hour.

Three layers, tested together because each covers what the others cannot: the platform rewrites
the sandbox's gateway file before the capability's hour is out, the gateway still serves an
expired token while its session has a turn running, and a refusal that remains is reported as a
refused credential, never as a missing branch.
"""

from __future__ import annotations

import pytest
from api.auth import git_gateway_token
from api.services import git_gateway_config
from api.services.git_credentials import GitCredentialBundle, inject_git_credentials_into_sandbox
from api.services.git_gateway import (
    EXPIRED_MESSAGE,
    NOT_OPENED_MESSAGE,
    GatewayRefusal,
    GitGateway,
)
from api.services.git_gateway_config import renew_gateway_config
from api.store import InMemorySessionStore
from git_engine.publish import PublishError, _Sandbox
from sandbox_driver.fake_driver import FakeSandboxDriver

from specifications.interfaces.sandbox import ExecResult, SandboxStatus
from specifications.interfaces.session import SessionRecord
from tests.support.git_gateway import capability_in, gateway_writes
from tests.support.sandbox import running

ORG, USER, SESSION = "org_cap", "user_cap", "sess"
HOUR = git_gateway_token.GIT_GATEWAY_TTL_SECONDS
START = 2_000_000.0


def _capability(driver: FakeSandboxDriver) -> str:
    return capability_in(gateway_writes(driver, SESSION)[-1])


async def _inject(driver: FakeSandboxDriver) -> None:
    bundle = GitCredentialBundle(
        token=None, mode="public", author_name="Bot", author_email="bot@example.org"
    )
    await inject_git_credentials_into_sandbox(
        driver, SESSION, bundle, org_id=ORG, user_id=USER, api_url="https://api.github.com"
    )


def test_an_expired_token_is_distinguished_from_a_forged_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    token = git_gateway_token.mint(SESSION, ORG, USER, now=START)

    assert git_gateway_token.verify(token, now=START + 10).session_id == SESSION
    with pytest.raises(git_gateway_token.GatewayCredentialExpired) as expired:
        git_gateway_token.verify(token, now=START + HOUR + 1)
    assert expired.value.grant.session_id == SESSION
    with pytest.raises(ValueError) as too_old:
        git_gateway_token.verify(
            token, now=START + HOUR + git_gateway_token.EXPIRED_GRACE_SECONDS + 1
        )
    assert not isinstance(too_old.value, git_gateway_token.GatewayCredentialExpired)
    with pytest.raises(ValueError):
        git_gateway_token.verify(token[:-4] + "AAAA", now=START)


@pytest.mark.asyncio
async def test_the_gateway_file_gets_a_new_capability_once_less_than_twenty_minutes_remain(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    driver = running(FakeSandboxDriver(), SESSION)
    driver.script_command("git config", ExecResult(0, "", "", 0))
    clock = {"now": START}
    monkeypatch.setattr(git_gateway_token.time, "time", lambda: clock["now"])
    monkeypatch.setattr(git_gateway_config.time, "time", lambda: clock["now"])
    await _inject(driver)
    first = _capability(driver)

    clock["now"] = START + HOUR - git_gateway_token.RENEW_BEFORE_SECONDS - 60
    await renew_gateway_config(driver, SESSION)
    assert gateway_writes(driver, SESSION) == [gateway_writes(driver, SESSION)[0]], "time left"

    clock["now"] = START + HOUR - git_gateway_token.RENEW_BEFORE_SECONDS + 60
    await renew_gateway_config(driver, SESSION)
    renewed = _capability(driver)
    assert renewed != first
    grant = git_gateway_token.verify(renewed, now=clock["now"])
    assert grant.expires_at == int(clock["now"]) + HOUR
    await renew_gateway_config(driver, SESSION)
    assert len(gateway_writes(driver, SESSION)) == 2, "renewed once, not at every heartbeat"


@pytest.mark.asyncio
async def test_a_stopped_sandbox_is_not_started_to_renew_its_file(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    driver = running(FakeSandboxDriver(), SESSION)
    driver.script_command("git config", ExecResult(0, "", "", 0))
    await _inject(driver)
    await driver.hibernate_sandbox(SESSION)

    await renew_gateway_config(driver, SESSION, force=True)

    assert len(gateway_writes(driver, SESSION)) == 1
    assert await driver.get_status(SESSION) != SandboxStatus.RUNNING


@pytest.mark.asyncio
async def test_an_expired_capability_is_served_only_while_the_session_has_a_turn_running() -> None:
    store = InMemorySessionStore()
    await store.create_session(
        SessionRecord(session_id=SESSION, tenant_org_id=ORG, tenant_user_id=USER, title="t")
    )
    gateway = GitGateway(db_mgr=None, store=store, git_engine=None)
    token = git_gateway_token.mint(SESSION, ORG, USER, now=START)
    with pytest.raises(git_gateway_token.GatewayCredentialExpired) as expired:
        git_gateway_token.verify(token, now=START + HOUR + 5)
    grant = expired.value.grant

    with pytest.raises(GatewayRefusal) as idle:
        await gateway.authorize(grant, expired=True)
    assert idle.value.status == 401 and str(idle.value) == EXPIRED_MESSAGE

    record = await store.get_session(SESSION, ORG)
    assert record is not None
    record.is_processing = True
    await store.update_session(record)
    await gateway.authorize(grant, expired=True)


def _sandbox_refused_with(stderr: str) -> tuple[_Sandbox, FakeSandboxDriver]:
    driver = running(FakeSandboxDriver(), SESSION)
    driver.script_command("git fetch", ExecResult(128, "", stderr, 0))
    return _Sandbox(driver, SESSION, "/workspace/app"), driver


@pytest.mark.asyncio
async def test_a_refused_credential_is_not_reported_as_a_missing_branch() -> None:
    sandbox, driver = _sandbox_refused_with(f"fatal: unable to access: {EXPIRED_MESSAGE}")

    with pytest.raises(PublishError, match="credential for the platform was refused"):
        await sandbox.fetch_branch("master", required=False)
    fetches = [c for _, c in driver.exec_calls if "git fetch" in c]
    assert len(fetches) == 1, "a refusal is reported, not retried"


@pytest.mark.asyncio
async def test_a_repository_not_opened_yet_is_for_the_agent_to_open() -> None:
    refusal = NOT_OPENED_MESSAGE.format(repository="acme/app")
    sandbox, _ = _sandbox_refused_with(
        f"remote: {refusal}\nfatal: unable to access: The requested URL returned error: 403"
    )

    with pytest.raises(PublishError, match="Open it with clone_repository") as refused:
        await sandbox.fetch_branch("master", required=False)
    assert "report it to the person" not in str(refused.value)


@pytest.mark.asyncio
async def test_a_branch_that_is_really_missing_is_still_just_missing() -> None:
    sandbox, _ = _sandbox_refused_with("fatal: couldn't find remote ref refs/heads/nope")

    assert await sandbox.fetch_branch("nope", required=False) is False
