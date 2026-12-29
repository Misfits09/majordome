"""What CI webhooks do to a session that follows a pull request, through the webhook route:
CI is one result per commit, however many workflows report it."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
from collections.abc import AsyncIterator
from types import SimpleNamespace
from typing import Any

import pytest
from agent_core.tools import github_client, github_prs
from agent_core.tools.github_checks import commit_checks
from agent_core.turn_stop import TurnStops
from api.events import AsyncIOEventBus
from api.main import app
from api.services import ci_state, github_events, merge_conflicts
from api.services import waits as waits_service
from api.services.accepted_turns import memory_rows
from api.services.github_watches import (
    MAX_WAKES_PER_WATCH,
    GithubWatchStore,
    pushed_head,
    record_publication,
)
from api.services.metrics import SessionWriteLocks
from api.services.waits import InMemoryWaitStore, SessionWait
from api.store import InMemorySessionStore
from api.turns import tasks as turn_tasks
from api.turns.shared import _background_tasks
from api.turns.waits import checks_of_head
from git_engine.config import GitEngineSettings
from git_engine.engine import GitEngine
from httpx import ASGITransport, AsyncClient

from specifications.interfaces.events import EventType, SessionEvent
from specifications.interfaces.git import RepoEvent
from specifications.interfaces.session import SessionRecord
from tests.fake_github import ACCESS, FakeGithub, check_run
from tests.turn_harness import run_turn

SECRET = "forge-events-test-secret"
ORG = "default_org"
SHA = "a" * 40
OLD = "b" * 40


class Wired:
    def __init__(self) -> None:
        self.github = FakeGithub()
        self.github.head = SHA
        self.started: list[str] = []
        self.events: list[SessionEvent] = []
        self.waits = InMemoryWaitStore()

    async def post(self, event: str, payload: dict[str, Any]) -> None:
        body = json.dumps(
            {"repository": {"full_name": "acme/api"}, "sender": {"login": "dev"}, **payload}
        ).encode()
        signature = "sha256=" + hmac.new(SECRET.encode(), body, hashlib.sha256).hexdigest()
        headers = {"X-GitHub-Event": event, "X-Hub-Signature-256": signature}
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post("/v1/webhooks/github", content=body, headers=headers)
        assert response.status_code == 200, response.text

    async def suite(self, conclusion: str = "success", sha: str = SHA) -> None:
        await self.post(
            "check_suite",
            {
                "action": "completed",
                "check_suite": {
                    "conclusion": conclusion,
                    "head_branch": "agent/fix",
                    "head_sha": sha,
                    "app": {"name": "GitHub Actions"},
                    "pull_requests": [{"number": 7}],
                },
            },
        )

    async def workflow(self, conclusion: str = "success", sha: str = SHA) -> None:
        await self.post(
            "workflow_run",
            {
                "action": "completed",
                "workflow_run": {
                    "conclusion": conclusion,
                    "name": "tests",
                    "head_branch": "agent/fix",
                    "head_sha": sha,
                    "pull_requests": [{"number": 7}],
                },
            },
        )

    async def wait_for(self, kind: str) -> SessionWait:
        return await self.waits.create_wait(
            SessionWait(
                id=f"wait_{kind}",
                session_id="s1",
                tenant_org_id=ORG,
                kind=kind,
                target="acme/api#7",
                deadline=2**31,
            )
        )

    async def open_waits(self) -> list[str]:
        return [w.kind for w in await self.waits.list_active_waits("s1", ORG)]

    async def watch(self) -> Any:
        (watch,) = await GithubWatchStore(None).for_session(ORG, "s1", active_only=False)
        return watch

    def notices(self) -> list[str]:
        return [
            e.payload["summary"] for e in self.events if e.payload.get("kind") == "watch.wake_limit"
        ]


@pytest.fixture
async def wired(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Wired]:
    found = Wired()
    store = InMemorySessionStore()
    await store.create_session(
        SessionRecord(session_id="s1", tenant_org_id=ORG, tenant_user_id="u", title="t")
    )
    bus = AsyncIOEventBus()

    async def publish(event: SessionEvent) -> None:
        if event.event_type == EventType.GITHUB_EVENT:
            found.events.append(event)

    monkeypatch.setattr(bus, "publish", publish)
    for name, value in (
        ("session_store", store),
        ("event_bus", bus),
        ("session_write_locks", SessionWriteLocks(8)),
        ("git_engine", GitEngine(settings=GitEngineSettings(github_webhook_secret=SECRET))),
        ("wait_store", found.waits),
        ("db_manager", None),
        ("orchestrator", SimpleNamespace(stops=TurnStops(), is_running=lambda _session: False)),
    ):
        monkeypatch.setattr(app.state, name, value, raising=False)
    monkeypatch.delenv("MAJORDOME_WEBHOOK_ORG_ID", raising=False)

    async def access(*_args: Any) -> Any:
        return ACCESS

    monkeypatch.setattr(ci_state, "github_read_access", access)
    monkeypatch.setattr(github_client, "request", found.github.request)

    async def start(
        _app: Any, org: str, session: str, prompt: str, *, ends_waits: Any = (), **_: Any
    ) -> bool:
        found.started.append(prompt)
        for wait_id in ends_waits:  # As accepting the turn does.
            await found.waits.resolve_wait(session, wait_id, org)
        return True

    monkeypatch.setattr(github_events, "start_turn_on_session", start)
    await GithubWatchStore(None).watch(ORG, "s1", "acme/api", pr_number=7)
    yield found


async def test_the_first_of_two_workflows_neither_wakes_nor_ends_the_wait(wired: Wired) -> None:
    await wired.wait_for("ci_status")
    wired.github.check_runs = [
        check_run("lint", "success"),
        check_run("tests", None, "in_progress"),
    ]

    await wired.suite("success")

    assert wired.started == [] and await wired.open_waits() == ["ci_status"]

    wired.github.check_runs[1] = check_run("tests", "failure")
    await wired.suite("failure")

    assert len(wired.started) == 1 and "failed: tests" in wired.started[0]
    assert await wired.open_waits() == []


async def test_one_result_of_a_commit_wakes_once_however_many_events_report_it(
    wired: Wired,
) -> None:
    wired.github.check_runs = [check_run("lint", "success"), check_run("tests", "success")]

    for report in (wired.suite, wired.suite, wired.workflow):
        await report("success")

    assert len(wired.started) == 1 and (await wired.watch()).wakes_used == 1


async def test_reading_ci_for_a_card_leaves_its_wake_due(
    wired: Wired, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A Slack card reads the same checks as a wait, but the agent is told nothing by it."""
    monkeypatch.setattr("api.turns.waits.github_read_access", ci_state.github_read_access)
    record = await app.state.session_store.get_session("s1", ORG)
    wired.github.check_runs = [check_run("tests", "failure")]

    assert await checks_of_head(app, record, "acme/api", 7) == "failure"
    await wired.suite("failure")

    assert len(wired.started) == 1 and "failed: tests" in wired.started[0]


async def test_a_failure_wakes_at_once_while_other_workflows_run(wired: Wired) -> None:
    wired.github.check_runs = [
        check_run("lint", "failure"),
        check_run("tests", None, "in_progress"),
    ]

    await wired.suite("failure")

    assert len(wired.started) == 1 and "failed: lint" in wired.started[0]


async def test_a_workflow_event_answers_the_ci_wait_and_never_the_review_wait(
    wired: Wired,
) -> None:
    await wired.wait_for("review")
    await wired.wait_for("ci_status")
    wired.github.check_runs = [check_run("tests", "success")]

    await wired.workflow("success")

    assert await wired.open_waits() == ["review"]


@pytest.mark.parametrize("event", ["suite", "workflow"])
async def test_ci_of_an_older_commit_never_wakes(wired: Wired, event: str) -> None:
    await record_publication(None, app.state.session_store, ORG, "s1", "acme/api", "agent/fix", SHA)
    wired.github.check_runs = [check_run("tests", "failure")]

    await getattr(wired, event)("failure", OLD)

    assert wired.started == []


async def test_a_commit_status_is_an_event_and_counts_as_ci(wired: Wired) -> None:
    await record_publication(None, app.state.session_store, ORG, "s1", "acme/api", "agent/fix", SHA)
    wired.github.statuses = [{"context": "ci/jenkins", "state": "failure"}]

    await wired.post(
        "status",
        {
            "sha": SHA,
            "state": "failure",
            "context": "ci/jenkins",
            "branches": [{"name": "agent/fix", "commit": {"sha": SHA}}],
        },
    )

    assert len(wired.started) == 1 and "ci/jenkins" in wired.started[0]


async def test_the_wake_limit_is_said_once_and_a_new_commit_starts_the_count_again(
    wired: Wired,
) -> None:
    async def fail(commit: str) -> None:
        wired.github.check_runs = [check_run("tests", "failure")]
        await wired.suite("failure", commit)

    for number in range(MAX_WAKES_PER_WATCH + 2):
        await fail(f"{number:040d}")

    assert len(wired.started) == MAX_WAKES_PER_WATCH
    assert "last time" in wired.started[-1] and len(wired.notices()) == 1

    # A push to the pull request, whoever made it.
    pull = {"number": 7, "head": {"ref": "agent/fix", "sha": "c" * 40}}
    await wired.post("pull_request", {"action": "synchronize", "pull_request": pull})
    await fail("c" * 40)
    assert len(wired.started) == MAX_WAKES_PER_WATCH + 1

    # The session publishing a commit.
    store = app.state.session_store
    for number in range(MAX_WAKES_PER_WATCH + 2):
        await fail(f"{number + 100:040d}")
    before = len(wired.started)
    await record_publication(None, store, ORG, "s1", "acme/api", "agent/fix", "d" * 40)
    await fail("d" * 40)
    assert len(wired.started) == before + 1


async def test_a_message_a_person_sends_starts_the_count_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(GithubWatchStore, "_MEMORY", {})
    store = InMemorySessionStore()
    watches = GithubWatchStore(None)

    async def exhausted(session_id: str) -> int:
        watch = await watches.watch("org_wakes", session_id, "acme/api", pr_number=7)
        while await watches.claim_wake(watch) is not None:
            pass
        return (await watches.for_session("org_wakes", session_id))[0].wakes_used

    await run_turn("org_wakes", store=store, author="u1")
    assert await exhausted("session_org_wakes") == MAX_WAKES_PER_WATCH

    # A turn the platform starts is not a person writing.
    await run_turn("org_wakes", store=store, synthetic_prompt=True)
    assert (await watches.for_session("org_wakes", "session_org_wakes"))[0].wakes_used == 5

    await run_turn("org_wakes", store=store, author="u1", prompt="go")
    assert (await watches.for_session("org_wakes", "session_org_wakes"))[0].wakes_used == 0


@pytest.mark.parametrize(
    ("status", "conclusion", "expected"),
    [
        *[(s, None, "pending") for s in ("queued", "in_progress", "waiting", "requested")],
        ("pending", None, "pending"),
        *[("completed", c, "passed") for c in ("success", "neutral", "skipped")],
        *[
            ("completed", c, "failed")
            for c in ("failure", "cancelled", "timed_out", "action_required", "stale")
        ],
        ("completed", "startup_failure", "failed"),
    ],
)
async def test_every_check_status_and_conclusion_github_documents(
    monkeypatch: pytest.MonkeyPatch, status: str, conclusion: str | None, expected: str
) -> None:
    github = FakeGithub()
    github.check_runs = [check_run("ok", "success"), check_run("other", conclusion, status)]
    monkeypatch.setattr(github_client, "request", github.request)

    verdict = ci_state.github_verdict(await commit_checks(ACCESS, "acme/api", SHA))

    assert verdict.state == expected


@pytest.mark.parametrize("actions_readable", [True, False])
async def test_a_workflow_that_failed_to_start_or_is_still_to_run_is_not_passed(
    monkeypatch: pytest.MonkeyPatch, actions_readable: bool
) -> None:
    github = FakeGithub()
    github.check_runs = [check_run("lint", "success")]
    actions = {"name": "GitHub Actions", "slug": "github-actions"}
    # An app that may write checks and never does leaves a queued suite on every commit.
    silent = {"status": "queued", "latest_check_runs_count": 0, "app": {"name": "Bot"}}
    broken = {
        "status": "completed",
        "conclusion": "startup_failure",
        "latest_check_runs_count": 0,
        "app": actions,
    }
    github.suites = [silent]
    if not actions_readable:
        github.workflow_runs = None
    monkeypatch.setattr(github_client, "request", github.request)

    async def state() -> str:
        return ci_state.github_verdict(await commit_checks(ACCESS, "acme/api", SHA)).state

    assert await state() == "passed"
    github.suites = [silent, broken]
    assert await state() == "failed"
    github.suites = [{**broken, "status": "queued", "conclusion": None}]
    if actions_readable:
        github.workflow_runs = [{"name": "deploy", "status": "waiting"}]
    assert await state() == "pending"


async def test_checks_past_the_first_page_are_read(monkeypatch: pytest.MonkeyPatch) -> None:
    github = FakeGithub()
    github.check_runs = [check_run(f"shard-{n}", "success") for n in range(130)]
    github.check_runs.append(check_run("last", "failure"))
    monkeypatch.setattr(github_client, "request", github.request)

    verdict = ci_state.github_verdict(await commit_checks(ACCESS, "acme/api", SHA))

    assert verdict.failed == ("last",) and verdict.total == 131


async def test_events_arriving_together_wake_once(wired: Wired) -> None:
    wired.github.check_runs = [check_run("tests", "success")]

    await asyncio.gather(*(wired.suite("success") for _ in range(8)))

    assert len(wired.started) == 1


async def test_results_arriving_together_end_the_ci_wait_with_one_turn(
    wired: Wired, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = app.state.session_store
    read = store.get_session

    async def slow_read(*args: Any, **kwargs: Any) -> Any:
        # As a database answers: the events overlap between asking whether a turn runs and
        # starting one.
        await asyncio.sleep(0.02)
        return await read(*args, **kwargs)

    spawned: list[str] = []

    def spawn(**request: Any) -> object:
        spawned.append(request["prompt"])
        return object()

    # The real start of a turn: it ends the waits it follows, or starts nothing.
    monkeypatch.setattr(github_events, "start_turn_on_session", turn_tasks.start_turn_on_session)
    monkeypatch.setattr(turn_tasks, "_spawn_background_turn", spawn)
    monkeypatch.setattr(waits_service, "_in_memory_wait_store", wired.waits)
    monkeypatch.setattr(store, "get_session", slow_read)
    memory_rows.clear()
    await wired.wait_for("ci_status")
    wired.github.check_runs = [check_run("tests", "failure")]

    await asyncio.gather(wired.suite("failure"), wired.workflow("failure"), wired.suite("failure"))

    assert len(spawned) == 1 and await wired.open_waits() == []
    assert (await wired.watch()).wakes_used == 0
    memory_rows.clear()


async def _synchronize(wired: Wired, before: str, after: str) -> None:
    await wired.post(
        "pull_request",
        {
            "action": "synchronize",
            "before": before,
            "after": after,
            "pull_request": {"number": 7, "head": {"ref": "agent/fix", "sha": after}},
        },
    )


async def _pushed_by_the_session(sha: str) -> None:
    store = app.state.session_store
    await record_publication(None, store, ORG, "s1", "acme/api", "agent/fix", sha)


@pytest.mark.parametrize("event", ["suite", "workflow"])
async def test_ci_of_a_commit_someone_added_on_top_of_the_sessions_wakes_it(
    wired: Wired, event: str
) -> None:
    theirs = "c" * 40
    await _pushed_by_the_session(SHA)
    await _synchronize(wired, SHA, theirs)
    wired.github.check_runs = [check_run("tests", "failure")]

    await getattr(wired, event)("failure", SHA)
    assert wired.started == []
    await getattr(wired, event)("failure", theirs)

    assert len(wired.started) == 1 and "failed: tests" in wired.started[0]


async def test_a_late_notice_of_an_older_push_does_not_move_the_commit_followed(
    wired: Wired,
) -> None:
    first, second = "c" * 40, "d" * 40
    await _pushed_by_the_session(first)
    await _pushed_by_the_session(second)
    await _synchronize(wired, OLD, first)
    wired.github.check_runs = [check_run("tests", "failure")]

    await wired.suite("failure", first)

    record = await app.state.session_store.get_session("s1")
    assert pushed_head(record.metadata, "acme/api", "agent/fix") == second
    assert wired.started == []


async def test_a_forge_that_names_no_previous_head_is_followed_from_the_last_one_seen(
    wired: Wired,
) -> None:
    await _pushed_by_the_session(SHA)
    for head in (SHA[:12], "c" * 12):
        moved = RepoEvent(
            kind="pull_request.synchronized",
            repo_full_name="acme/api",
            summary="New commits.",
            pr_numbers=(7,),
            branch="agent/fix",
            head_sha=head,
            trusted=True,
            forge="bitbucket",
        )
        await github_events.deliver_repo_event(app, ORG, moved)

    record = await app.state.session_store.get_session("s1")
    assert pushed_head(record.metadata, "acme/api", "agent/fix") == "c" * 12


async def test_an_app_that_may_not_read_commit_statuses_still_reads_its_checks(
    wired: Wired, monkeypatch: pytest.MonkeyPatch
) -> None:
    wired.github.statuses = None
    wired.github.check_runs = [check_run("tests", "success")]
    monkeypatch.setattr(github_prs, "request", wired.github.request)

    listed = await github_prs.checks(ACCESS, "acme/api", 7)
    await wired.suite("success")

    assert "success  tests" in listed and "Commit statuses could not be read" in listed
    (woken,) = wired.started
    assert "finished and passed" in woken and "Commit statuses could not be read" in woken


async def test_a_suite_cancelled_for_another_run_of_its_workflow_is_not_a_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    github = FakeGithub()
    github.check_runs = [check_run("tests", "success")]
    actions = {"name": "GitHub Actions", "slug": "github-actions"}
    github.suites = [
        {
            "id": 1,
            "status": "completed",
            "conclusion": "cancelled",
            "latest_check_runs_count": 0,
            "app": actions,
        }
    ]
    github.workflow_runs = [
        {"name": "ci", "status": "completed", "conclusion": "cancelled", "check_suite_id": 1},
        {"name": "ci", "status": "completed", "conclusion": "success", "check_suite_id": 2},
    ]
    monkeypatch.setattr(github_client, "request", github.request)

    assert ci_state.github_verdict(await commit_checks(ACCESS, "acme/api", SHA)).state == "passed"

    github.workflow_runs = github.workflow_runs[:1]
    assert ci_state.github_verdict(await commit_checks(ACCESS, "acme/api", SHA)).state == "failed"


async def _settle_background() -> None:
    while pending := [task for task in _background_tasks if not task.done()]:
        await asyncio.gather(*pending)


async def test_a_push_that_makes_a_followed_pull_request_conflict_wakes_it_once(
    wired: Wired, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(merge_conflicts, "CHECK_DELAYS_SECONDS", (0.0, 0.0, 0.0))
    pull: dict[str, Any] = {"base": {"ref": "main"}, "state": "open", "mergeable": None}
    wired.github.pull = pull
    reads: list[str] = []

    async def request(access: Any, method: str, path: str, **kwargs: Any) -> Any:
        reads.append(path)
        answer = await wired.github.request(access, method, path, **kwargs)
        # GitHub has worked it out by the second read.
        if len(reads) == 1:
            return {**answer, "mergeable": None}
        return {**answer, "mergeable": pull["mergeable"]}

    monkeypatch.setattr(github_client, "request", request)

    async def push(branch: str) -> None:
        await wired.post("push", {"ref": f"refs/heads/{branch}", "after": "e" * 40})
        await _settle_background()

    pull["mergeable"] = False
    await push("some/other-branch")
    assert wired.started == []

    await push("main")
    await push("main")

    assert len(wired.started) == 1 and "conflicts with `main`" in wired.started[0]
    assert (await wired.watch()).wakes_used == 1

    pull["mergeable"] = True
    await push("main")
    pull["mergeable"] = False
    wired.github.head = "f" * 40
    await push("main")

    assert len(wired.started) == 2


async def test_a_gitlab_or_bitbucket_push_names_the_branch_to_check(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine = GitEngine(settings=GitEngineSettings(github_webhook_secret=SECRET))
    for forge in engine.forges.values():
        monkeypatch.setattr(forge, "verify_webhook", lambda *_: None)

    gitlab = engine.forges["gitlab"].pushed_branches(
        json.dumps(
            {"ref": "refs/heads/main", "project": {"path_with_namespace": "Group/App"}}
        ).encode(),
        {"X-Gitlab-Event": "Push Hook"},
    )
    bitbucket = engine.forges["bitbucket"].pushed_branches(
        json.dumps(
            {
                "repository": {"full_name": "team/app"},
                "push": {
                    "changes": [
                        {"new": {"type": "branch", "name": "main", "target": {"hash": "abc"}}},
                        {"new": {"type": "tag", "name": "v1"}},
                        {"new": None},
                    ]
                },
            }
        ).encode(),
        {"X-Event-Key": "repo:push"},
    )

    assert [(p.repo_full_name, p.branch) for p in gitlab] == [("group/app", "main")]
    assert [(p.repo_full_name, p.branch) for p in bitbucket] == [("team/app", "main")]

    said: dict[str, Any] = {}

    async def merge_request(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        return said

    monkeypatch.setattr(engine.forges["gitlab"], "_request", merge_request)
    for answer, expected in (
        ({"merge_status": "checking", "has_conflicts": False}, None),
        ({"merge_status": "cannot_be_merged", "has_conflicts": True}, True),
        ({"merge_status": "can_be_merged", "has_conflicts": False}, False),
    ):
        said.update(answer)
        assert await engine.forges["gitlab"].conflicted("group/app", 1, "token") is expected
