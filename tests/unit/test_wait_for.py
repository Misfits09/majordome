"""Unit tests for the wait_for tool and durable waiting lifecycle (Item F1)."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest
from agent_core.tools.registry import ToolRegistry
from sandbox_driver.fake_driver import FakeSandboxDriver

from specifications.interfaces.agent import WaitOutcome
from tests.turn_harness import run_turn


def _ctx(pushed: dict[str, str] | None = None) -> Any:
    """A turn context whose stored session says which heads it pushed."""
    record = SimpleNamespace(metadata={"pushed_heads": pushed or {}})

    async def get_session(_session_id: str, **_options: Any) -> Any:
        return record

    return SimpleNamespace(
        session_id="s",
        session=SimpleNamespace(tenant_org_id="org"),
        req=SimpleNamespace(
            store=SimpleNamespace(get_session=get_session), git_engine=None, db_mgr=None
        ),
    )


def _on_github() -> Any:
    from api.turns.waits import _Target

    return _Target("ci_status", "acme/api#7", 1800, repo="acme/api", number=7)


@pytest.mark.asyncio
async def test_wait_for_tool_callback() -> None:
    session_id = "s_wait_tool"
    registry = ToolRegistry(driver=FakeSandboxDriver(), session_id=session_id)

    recorded_wait: list[tuple[str, str, int | None, str | None]] = []

    async def fake_wait_cb(
        target: str, identifier: str, timeout_seconds: int | None, sha: str | None
    ) -> WaitOutcome:
        recorded_wait.append((target, identifier, timeout_seconds, sha))
        return WaitOutcome(f"Wrote wait {target}", registered=True)

    registry._on_wait_for_callback = fake_wait_cb

    result = await registry.call_tool(
        "wait_for",
        {
            "target": "ci_status",
            "identifier": "org/repo#42",
            "timeout_seconds": 300,
            "sha": "abc123",
        },
    )
    assert result == "Wrote wait ci_status"
    assert recorded_wait == [("ci_status", "org/repo#42", 300, "abc123")]


@pytest.mark.asyncio
async def test_orchestrator_terminates_turn_on_wait_for() -> None:
    outcome = await run_turn(
        "org_wait",
        script=[("wait_for", {"target": "time", "identifier": "5"})],
    )

    # Status should contain waiting event and final status should be waiting
    status_events = outcome.events_of("status_changed")
    waiting_statuses = [e for e in status_events if e.payload.get("status") == "waiting"]
    assert len(waiting_statuses) >= 1
    # Check that wait_started event was also emitted
    wait_started_events = outcome.events_of("wait_started")
    assert len(wait_started_events) >= 1
    assert wait_started_events[0].payload.get("wait_type") == "time"
    assert "time" in wait_started_events[0].payload.get("reason", "")


@pytest.mark.asyncio
async def test_check_github_ci_poll_scenarios(monkeypatch: pytest.MonkeyPatch) -> None:

    from api.services.git_credentials import GitCredentialBundle
    from api.turns.waits import _check_github_ci_poll

    ctx = _ctx()
    bundle = GitCredentialBundle(
        token="ghp_test",
        mode="member",
        author_name="Tester",
        author_email="test@example.com",
        user_token="ghp_test",
    )

    # Mock _github_read_access to return a mock GithubAccess
    from specifications.interfaces.agent import GithubAccess

    access = GithubAccess("ghp_test", "https://api.github.com", "user")

    async def fake_access_fn(*_args: Any) -> GithubAccess:
        return access

    monkeypatch.setattr("api.turns.waits.github_read_access", fake_access_fn)

    # 1. Any check failed -> should wake immediately
    async def mock_gh_request_fail(
        acc: Any, method: str, path: str, **kwargs: Any
    ) -> dict[str, Any]:
        if "pulls" in path:
            return {"head": {"sha": "sha123"}}
        if "check-runs" in path:
            return {
                "check_runs": [
                    {"name": "lint", "status": "completed", "conclusion": "success"},
                    {"name": "test-suite", "status": "completed", "conclusion": "failure"},
                ]
            }
        return {"statuses": []}

    monkeypatch.setattr("agent_core.tools.github_client.request", mock_gh_request_fail)
    status, summary, should_wake = await _check_github_ci_poll(ctx, bundle, "acme/repo", 42)
    assert should_wake is True
    assert status == "failed"
    assert "test-suite" in summary

    # 2. In progress with 0 failures -> do NOT wake
    async def mock_gh_request_running(
        acc: Any, method: str, path: str, **kwargs: Any
    ) -> dict[str, Any]:
        if "pulls" in path:
            return {"head": {"sha": "sha123"}}
        if "check-runs" in path:
            return {
                "check_runs": [
                    {"name": "lint", "status": "completed", "conclusion": "success"},
                    {"name": "test-suite", "status": "in_progress", "conclusion": None},
                ]
            }
        return {"statuses": []}

    monkeypatch.setattr("agent_core.tools.github_client.request", mock_gh_request_running)
    status, summary, should_wake = await _check_github_ci_poll(ctx, bundle, "acme/repo", 42)
    assert should_wake is False
    assert status == "in_progress"

    # 3. All completed and green -> wake
    async def mock_gh_request_green(
        acc: Any, method: str, path: str, **kwargs: Any
    ) -> dict[str, Any]:
        if "pulls" in path:
            return {"head": {"sha": "sha123"}}
        if "check-runs" in path:
            return {
                "check_runs": [
                    {"name": "lint", "status": "completed", "conclusion": "success"},
                    {"name": "test-suite", "status": "completed", "conclusion": "success"},
                ]
            }
        return {"statuses": []}

    monkeypatch.setattr("agent_core.tools.github_client.request", mock_gh_request_green)
    status, summary, should_wake = await _check_github_ci_poll(ctx, bundle, "acme/repo", 42)
    assert should_wake is True
    assert status == "completed"
    assert "2 CI check(s) passed" in summary


def _github(
    check_runs: list[dict[str, Any]], mergeable_state: str = "clean", head: str = "sha12345678"
) -> Any:
    async def request(acc: Any, method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        if "pulls" in path:
            return {"head": {"sha": head, "ref": "feat/x"}, "mergeable_state": mergeable_state}
        if "check-runs" in path:
            return {"check_runs": check_runs}
        return {"statuses": []}

    return request


@pytest.mark.asyncio
async def test_waiting_on_settled_or_absent_ci_answers_at_once_instead_of_parking(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The agent waited 30+ minutes on CI that had already failed, and on pull requests where
    CI never runs (no checks at all, or a branch behind its base)."""
    from unittest.mock import MagicMock

    from api.turns import waits
    from api.turns.waits import _ci_already_settled

    from specifications.interfaces.agent import GithubAccess

    async def access(*_args: Any) -> GithubAccess:
        return GithubAccess("ghp_test", "https://api.github.com", "user")

    monkeypatch.setattr("api.turns.waits.github_read_access", access)
    monkeypatch.setattr(waits, "NO_CHECKS_GRACE_SECONDS", 0.0)
    bundle = MagicMock()

    failed = [{"name": "build", "status": "completed", "conclusion": "failure"}]
    monkeypatch.setattr("agent_core.tools.github_client.request", _github(failed))
    answer = await _ci_already_settled(_ctx(), bundle, _on_github())
    assert answer is not None and "CI failed" in answer and "No wait was registered" in answer

    monkeypatch.setattr("agent_core.tools.github_client.request", _github([], "behind"))
    answer = await _ci_already_settled(_ctx(), bundle, _on_github())
    assert answer is not None and "No CI check" in answer and "behind its base" in answer

    running = [{"name": "build", "status": "in_progress", "conclusion": None}]
    monkeypatch.setattr("agent_core.tools.github_client.request", _github(running))
    assert await _ci_already_settled(_ctx(), bundle, _on_github()) is None


@pytest.mark.asyncio
async def test_right_after_a_push_the_previous_heads_result_is_never_reported(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """session_3116245f7a pushed, then waited: the pull request still pointed at the previous
    commit, whose CI had failed, and the agent was told "CI failed" about a commit it had fixed."""
    from unittest.mock import MagicMock

    from api.turns import waits
    from api.turns.waits import _check_github_ci_poll, _ci_already_settled

    from specifications.interfaces.agent import GithubAccess

    async def access(*_args: Any) -> GithubAccess:
        return GithubAccess("ghp_test", "https://api.github.com", "user")

    monkeypatch.setattr("api.turns.waits.github_read_access", access)
    monkeypatch.setattr(waits, "NO_CHECKS_GRACE_SECONDS", 0.0)
    failed_old = [{"name": "build", "status": "completed", "conclusion": "failure"}]
    monkeypatch.setattr(
        "agent_core.tools.github_client.request", _github(failed_old, head="fc301bbc6aa")
    )
    pushed = _ctx({"acme/api@feat/x": "2955ddfd3ef"})

    status, summary, settled = await _check_github_ci_poll(pushed, MagicMock(), "acme/api", 7)
    assert (status, settled) == ("stale", False) and "not 2955ddfd" in summary
    assert await _ci_already_settled(pushed, MagicMock(), _on_github()) is None, "wait instead"

    named = await _check_github_ci_poll(_ctx(), MagicMock(), "acme/api", 7, "2955ddfd3ef")
    assert named[0] == "stale", "an explicit sha is honoured the same way"


@pytest.mark.asyncio
async def test_a_wait_that_settles_at_once_lets_the_turn_go_on(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The settled answer used to end the turn anyway: the session sat idle until a person typed."""
    from api.turns import waits

    async def settled(*_args: Any) -> str:
        return "CI failed on acme/api#7 (build). No wait was registered: act on this result now."

    monkeypatch.setattr(waits, "_ci_already_settled", settled)

    outcome = await run_turn(
        "org_wait_settled",
        script=[("wait_for", {"target": "ci_status", "identifier": "acme/api#7"})],
        final_text="Reading the failed job now.",
    )

    statuses = [e.payload.get("status") for e in outcome.events_of("status_changed")]
    assert "waiting" not in statuses
    assert not outcome.events_of("wait_started")
    assert "Reading the failed job now." in outcome.text_of_events(), "the next step ran"
    history = outcome.session.conversation_history
    assert not any("Waiting for" in (m.content or "") for m in history)


@pytest.mark.parametrize(
    ("identifier", "forge", "repo", "number"),
    [
        ("https://github.com/Acme/Api/pull/42", "github", "acme/api", 42),
        ("acme/api#42", "github", "acme/api", 42),
        ("https://gitlab.com/group/sub/app/-/merge_requests/12", "gitlab", "group/sub/app", 12),
        ("group/sub/app!12", "gitlab", "group/sub/app", 12),
        ("https://bitbucket.org/team/app/pull-requests/3", "bitbucket", "team/app", 3),
        # The short form of the session's own repository is on that repository's forge.
        ("group/own#5", "gitlab", "group/own", 5),
        ("#5", "gitlab", "group/own", 5),
    ],
)
def test_a_wait_names_a_pull_request_on_any_forge(
    identifier: str, forge: str, repo: str, number: int
) -> None:
    from types import SimpleNamespace

    from api.turns.waits import _target_of
    from git_engine.engine import GitEngine

    session = SimpleNamespace(
        metadata={"git_repo": "group/own"}, git_repo="https://gitlab.com/group/own.git"
    )
    ctx: Any = SimpleNamespace(session=session, req=SimpleNamespace(git_engine=GitEngine()))

    target = _target_of(ctx, "ci_status", identifier, None, None)

    assert (target.forge, target.repo, target.number) == (forge, repo, number)
    assert target.identifier == f"{repo}#{number}", "what a webhook's event is matched with"


@pytest.mark.parametrize(
    ("states", "settled", "says"),
    [
        (("success", "failure"), True, "CI failed on group/app#12 (job1)"),
        (("success", "pending"), False, ""),
        (("success", "success"), True, "All 2 CI job(s) passed"),
    ],
)
async def test_ci_on_gitlab_that_already_ended_is_a_result_not_a_wait(
    states: tuple[str, ...], settled: bool, says: str
) -> None:
    from types import SimpleNamespace

    from api.services.git_credentials import GitCredentialBundle
    from api.turns.waits import _ci_already_settled, _Target

    from specifications.interfaces.git_host import ChangeDetails, CiJob

    class _GitLab:
        async def change(self, _repo: str, number: int, _token: str) -> ChangeDetails:
            return ChangeDetails(number, "Fix", "open", "fix", "main", head_sha="abc1234567")

        async def jobs(self, _repo: str, _sha: str, _token: str) -> list[CiJob]:
            return [CiJob(str(i), f"job{i}", state) for i, state in enumerate(states)]

    ctx = _ctx()
    ctx.req.git_engine = SimpleNamespace(forges={"gitlab": _GitLab()})
    bundle = GitCredentialBundle(
        token="", mode="member", author_name="", author_email="", forge_tokens={"gitlab": "glpat"}
    )
    target = _Target("ci_status", "group/app#12", 60, forge="gitlab", repo="group/app", number=12)

    answer = await _ci_already_settled(ctx, bundle, target)

    assert (answer is not None) is settled
    assert says in (answer or "")


@pytest.mark.asyncio
@pytest.mark.parametrize("unreadable", ["raises", "unknown"])
async def test_a_poll_that_reads_nothing_does_not_end_the_watch_of_a_process(
    monkeypatch: pytest.MonkeyPatch, unreadable: str
) -> None:
    from api.turns import waits

    polls: list[int] = []

    async def get_process(*_: Any) -> Any:
        polls.append(len(polls))
        if len(polls) < 3:
            if unreadable == "raises":
                raise ConnectionError("the sandbox did not answer")
            return None
        return SimpleNamespace(running=False)

    monkeypatch.setattr(waits, "PROCESS_POLL_SECONDS", 0.001)
    monkeypatch.setattr("agent_core.tools.processes.get_process", get_process)
    ctx: Any = SimpleNamespace(session_id="s", req=SimpleNamespace(driver=object()))

    ended = await waits._process_exit(ctx, waits._Target("process_exit", "p0a1b2c", 60))

    assert ended is not None and ended.status == "completed" and len(polls) == 3


@pytest.mark.asyncio
async def test_a_process_that_can_no_longer_be_read_is_reported_as_such(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from api.turns import waits

    async def get_process(*_: Any) -> Any:
        raise ConnectionError("the sandbox is gone")

    monkeypatch.setattr(waits, "PROCESS_POLL_SECONDS", 0.001)
    monkeypatch.setattr("agent_core.tools.processes.get_process", get_process)
    ctx: Any = SimpleNamespace(session_id="s", req=SimpleNamespace(driver=object()))

    ended = await waits._process_exit(ctx, waits._Target("process_exit", "p0a1b2c", 60))

    assert ended is not None and ended.status == "failed"
    assert "could not be read" in ended.prompt


@pytest.mark.asyncio
async def test_a_review_given_before_the_wait_does_not_end_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The agent pushed the requested changes, waited, and woke on the old "changes
    requested"; past one page of reviews it was shown an old one for good."""
    from datetime import UTC, datetime
    from unittest.mock import MagicMock

    from agent_core.tools import github_client
    from api.turns import waits

    from tests.fake_github import ACCESS, FakeGithub

    github = FakeGithub()
    github.head = "new-head"

    async def access(*_args: Any) -> Any:
        return ACCESS

    monkeypatch.setattr(waits, "github_read_access", access)
    monkeypatch.setattr(github_client, "request", github.request)

    def review(state: str, day: str, login: str, commit: str = "old-head") -> dict[str, Any]:
        return {
            "state": state,
            "submitted_at": f"{day}T10:00:00Z",
            "user": {"login": login},
            "commit_id": commit,
        }

    since = int(datetime(2026, 6, 1, tzinfo=UTC).timestamp())

    async def poll() -> tuple[str, str, bool]:
        return await waits._check_github_review_poll(_ctx(), MagicMock(), "acme/api", 7, since)

    github.reviews = [review("CHANGES_REQUESTED", "2025-01-01", "early")]
    assert await poll() == ("pending", "", False)

    github.reviews += [review("COMMENTED", "2026-06-02", "chatty")] * 120
    github.reviews.append(review("APPROVED", "2026-06-03", "late"))
    status, summary, settled = await poll()
    assert (status, settled) == ("APPROVED", True) and "late" in summary

    # Of two new verdicts, the one about the commit now at the head is the answer.
    github.reviews += [
        review("CHANGES_REQUESTED", "2026-06-04", "on-head", "new-head"),
        review("APPROVED", "2026-06-05", "on-old"),
    ]
    assert "on-head" in (await poll())[1]
