"""Each ``harness.*`` setting changes what the platform does with external harnesses."""

from __future__ import annotations

import pytest
from api.services.harness import admission
from api.services.harness.admission import check, harness_setup_problem
from api.services.harness.credentials import HarnessCredentials
from api.services.harness.runners import isolation_problem
from api.services.model_credentials import ModelCredentialStore, NewCredential
from api.services.settings import save_org_config, save_user_config

from specifications.interfaces.harness import HarnessSpec, HarnessUnavailableError
from specifications.interfaces.session import SessionRecord

CLAUDE = HarnessSpec(kind="claude_code", auth="api_key")


def _session(org: str, **fields: object) -> SessionRecord:
    return SessionRecord(
        session_id=f"s-{org}", tenant_org_id=org, tenant_user_id="u1", title="t", **fields
    )  # type: ignore[arg-type]


async def _enable(org: str, **extra: object) -> None:
    await save_org_config(None, org, "harness", dict(extra), [])


@pytest.mark.setting("harness.blocked_kinds")
async def test_every_harness_runs_until_the_organization_blocks_it() -> None:
    assert await harness_setup_problem(None, "hs_kinds", "claude_code", "sandbox") is None
    await _enable("hs_kinds", blocked_kinds=["claude_code"])
    assert "blocked in this organization" in str(
        await harness_setup_problem(None, "hs_kinds", "claude_code", "sandbox")
    )
    assert await harness_setup_problem(None, "hs_kinds", "codex", "sandbox") is None


@pytest.mark.setting("harness.hosts")
async def test_a_host_the_organization_did_not_allow_is_refused() -> None:
    await _enable("hs_hosts", hosts=["runner"])
    assert "may not run on that host" in str(
        await harness_setup_problem(None, "hs_hosts", "claude_code", "sandbox")
    )
    assert await harness_setup_problem(None, "hs_hosts", "claude_code", "runner") is None


@pytest.mark.setting("harness.disabled_kinds")
async def test_the_operators_kill_switch_wins_over_the_organization(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _enable("hs_kill")
    monkeypatch.setenv("MAJORDOME_HARNESS_DISABLED_KINDS", "claude_code")
    assert "switched off" in str(
        await harness_setup_problem(None, "hs_kill", "claude_code", "sandbox")
    )


@pytest.mark.setting("harness.subscriptions_in_sandboxes")
async def test_subscriptions_run_in_sandboxes_only_with_the_operators_switch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _enable("hs_sub_sandbox")
    spec = HarnessSpec(kind="claude_code", auth="subscription")
    with pytest.raises(HarnessUnavailableError) as refused:
        await check(None, _session("hs_sub_sandbox"), "u1", spec)
    assert refused.value.error_kind == "harness_auth"
    monkeypatch.setenv("MAJORDOME_HARNESS_SUBSCRIPTIONS_IN_SANDBOXES", "true")
    assert await check(None, _session("hs_sub_sandbox"), "u1", spec) == spec
    with pytest.raises(HarnessUnavailableError, match="only you use"):
        await check(None, _session("hs_sub_sandbox", is_shared=True), "u1", spec)


@pytest.mark.setting("harness.max_concurrent_turns_per_member")
async def test_a_member_runs_at_most_the_allowed_harness_turns_at_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _enable("hs_concurrency", max_concurrent_turns_per_member=1)

    async def one_running(*_: object) -> int:
        return 1

    monkeypatch.setattr(admission, "running_harness_turns", one_running)
    with pytest.raises(HarnessUnavailableError) as refused:
        await check(None, _session("hs_concurrency"), "u1", CLAUDE)
    assert refused.value.error_kind == "harness_limit"


async def _subscription(store: ModelCredentialStore, org: str, accept: bool = True) -> str:
    stored = await store.create(
        org,
        NewCredential(
            owner_kind="member",
            owner_user_id="u1",
            provider="anthropic",
            api_key="sk-ant-oat01-x",
            kind="subscription",
        ),
    )
    if accept:
        await HarnessCredentials(None, store).accept_terms(org, stored.id)
    return stored.id


@pytest.mark.setting("harness.allow_subscriptions")
async def test_members_subscriptions_are_used_only_when_the_organization_allows_them() -> None:
    store = ModelCredentialStore(None)
    await _subscription(store, "hs_allow")
    credentials = HarnessCredentials(None, store)
    spec = HarnessSpec(kind="claude_code", auth="subscription")

    _, problem = await credentials.subscription_problem("hs_allow", "u1", spec)
    assert problem is not None and "does not allow" in problem
    await _enable("hs_allow", allow_subscriptions=True)
    found, problem = await credentials.subscription_problem("hs_allow", "u1", spec)
    assert problem is None and found is not None


@pytest.mark.setting("harness.org_keys")
async def test_organization_keys_pay_for_harness_turns_only_when_allowed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-platform")
    credentials = HarnessCredentials(None, ModelCredentialStore(None))
    arguments = {
        "org_id": "hs_org_keys",
        "owner_user_id": "u1",
        "requester": "u1",
        "spec": CLAUDE,
        "model": "claude-sonnet-5-5",
        "agent_id": None,
        "team_id": None,
    }
    with pytest.raises(HarnessUnavailableError):
        await credentials.resolve(**arguments)  # type: ignore[arg-type]
    await _enable("hs_org_keys", org_keys=True)
    credential = await credentials.resolve(**arguments)  # type: ignore[arg-type]
    assert credential.secret == "sk-ant-platform" and credential.key_source == "platform"


@pytest.mark.setting("harness.api_key_fallback")
async def test_a_spent_subscription_falls_back_to_the_members_key_only_when_they_chose(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    org = "hs_fallback"
    store = ModelCredentialStore(None)
    await _enable(org, allow_subscriptions=True)
    subscription = await _subscription(store, org)
    credentials = HarnessCredentials(None, store)
    await credentials.record_quota(
        org,
        subscription,
        {"windows": {"five_hour": {"status": "rejected", "resets_at": 4_000_000_000}}},
    )
    await store.create(
        org,
        NewCredential(
            owner_kind="member",
            owner_user_id="u1",
            provider="anthropic",
            api_key="sk-ant-api-member",
        ),
    )
    spec = HarnessSpec(kind="claude_code", auth="subscription_then_api_key")
    arguments = {
        "org_id": org,
        "owner_user_id": "u1",
        "requester": "u1",
        "spec": spec,
        "model": "claude-sonnet-5-5",
        "agent_id": None,
        "team_id": None,
    }

    with pytest.raises(HarnessUnavailableError) as limited:
        await credentials.resolve(**arguments)  # type: ignore[arg-type]
    assert limited.value.error_kind == "harness_limit" and limited.value.resets_at == 4_000_000_000
    await save_user_config(None, org, "u1", "harness", {"api_key_fallback": True})
    credential = await credentials.resolve(**arguments)  # type: ignore[arg-type]
    assert credential.kind == "api_key" and credential.secret == "sk-ant-api-member"


@pytest.mark.setting("harness.runner_native_allowed")
async def test_runners_without_a_container_need_the_organizations_consent() -> None:
    assert await isolation_problem(None, "hs_native", "container") is None
    assert "container" in str(await isolation_problem(None, "hs_native", "native"))
    await save_org_config(None, "hs_native", "harness", {"runner_native_allowed": True}, [])
    assert await isolation_problem(None, "hs_native", "native") is None
