"""A mission's required check on GitHub: opened when its run starts, completed with the agent's
verdict, failed closed when the run fails or gives none, and forced to fail by a failed
pre-check; the pre-checks the platform runs before the agent; and the review-mission options a
merge gate needs (whole-pull-request reviews, rules in another repository, topic filters)."""

from __future__ import annotations

import json
import os
import re
import subprocess
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from agent_core.tools import github_generic, github_prs
from agent_core.tools.github_client import GithubError
from agent_core.turn_stop import TurnStops
from api.services import mission_delivery
from api.services.github_write_access import github_write_access
from api.services.mission_checks import CHECK_KEY, PRE_CHECKS_KEY, checks_refusal_of
from api.services.mission_delivery import accept_output, complete_run
from api.services.mission_pre_checks import pre_check_step, run_pre_checks
from api.services.mission_records import RunStore
from api.services.mission_runs import _for_this_run, _new_session, prompt_for, start_run
from api.services.missions import MissionError, MissionStore, validate
from api.services.opened_repositories import OPENED_REPOSITORIES_KEY, opened_repositories
from api.turns.failure import FAILED_ANSWER_PREFIX
from git_engine.github_triggers import parse_github_trigger
from sandbox_driver.exceptions import SandboxTimeoutError
from sandbox_driver.fake_driver import FakeSandboxDriver

from specifications.interfaces.agent import GithubAccess
from specifications.interfaces.automation import (
    MAX_CHECK_SUMMARY_CHARS,
    MAX_PRE_CHECK_OUTPUT_CHARS,
    Delivery,
    Mission,
    MissionRun,
    MissionTrigger,
    PreCheck,
    TriggerEvent,
    TriggerFilter,
    event_for,
    matches,
    trigger_delay,
)
from specifications.interfaces.llm import ChatMessage
from specifications.interfaces.sandbox import ExecResult, SandboxStatus
from tests.support.sandbox import running

# The branch the pull request targets when GitHub is asked.
BASE = {"now": "main"}


@pytest.fixture(autouse=True)
def _fresh() -> Any:
    BASE["now"] = "main"
    RunStore._MEMORY.clear()
    mission_delivery.reset_memory()
    yield
    RunStore._MEMORY.clear()
    mission_delivery.reset_memory()


def _gate(**overrides: Any) -> Mission:
    base = Mission(
        id="",
        org_id="org1",
        name="Sandbox review",
        instructions="Check the pull request against the guidelines.",
        scope="org",
        created_by="u1",
        mode="review",
        triggers=(MissionTrigger("github_pr"),),
        deliveries=(Delivery("session"), Delivery("github_check", check_name="sandbox-review")),
    )
    return replace(base, **overrides)


def _event(**overrides: Any) -> TriggerEvent:
    base = TriggerEvent(
        source="github_pr",
        repository="acme/app",
        number=7,
        title="Add a page",
        branch="feat/page",
        base_branch="main",
        head_sha="head111",
        base_sha="base000",
        trusted=True,
    )
    return replace(base, **overrides)


class _Store:
    def __init__(self) -> None:
        self.records: dict[str, Any] = {}

    async def get_session(self, session_id: str, *_: Any, **__: Any) -> Any:
        return self.records.get(session_id)

    async def create_session(self, record: Any) -> None:
        self.records[record.session_id] = record

    async def delete_session(self, session_id: str, tenant_org_id: str | None = None) -> bool:
        return self.records.pop(session_id, None) is not None

    async def mutate_session(self, session_id: str, _org: str, fn: Any) -> bool:
        fn(self.records[session_id])
        return True


class _Task:
    def add_done_callback(self, _: Any) -> None:
        return None


@pytest.fixture
def github(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str, dict[str, Any]]]:
    """Every call the platform makes to GitHub's REST API, answered as GitHub would."""
    calls: list[tuple[str, str, dict[str, Any]]] = []

    async def request(_access: Any, method: str, path: str, **kw: Any) -> Any:
        calls.append((method, path, dict(kw.get("body") or {})))
        if method == "GET":
            return {"base": {"ref": BASE["now"]}}
        return {"id": 4242} if method == "POST" else {}

    async def access(_app: Any, _org: str, _repository: str) -> GithubAccess:
        return GithubAccess("ghs_app", "https://api.github.com", "the organization's GitHub App")

    monkeypatch.setattr(github_prs, "request", request)
    monkeypatch.setattr(mission_delivery, "_github_access", access)
    return calls


async def _started(
    monkeypatch: pytest.MonkeyPatch, mission: Mission
) -> tuple[Any, Mission, str, list[dict[str, Any]]]:
    spawned: list[dict[str, Any]] = []

    def spawn(**kw: Any) -> _Task:
        spawned.append(kw)
        return _Task()

    monkeypatch.setattr("api.turns.tasks._spawn_background_turn", spawn)
    store = _Store()
    app = SimpleNamespace(
        state=SimpleNamespace(
            session_store=store,
            orchestrator=SimpleNamespace(stops=TurnStops()),
            event_bus=object(),
            db_manager=None,
            mission_store=MissionStore(None),
        )
    )
    mission = await app.state.mission_store.create(mission, {})
    outcome = await start_run(app, mission, _event())
    return app, mission, outcome.run_id, spawned


def _verdict(run_id: str, conclusion: str = "success") -> dict[str, Any]:
    return {
        "github_check": {
            "run": run_id,
            "conclusion": conclusion,
            "title": "Looks fine",
            "summary": "Fine.",
        }
    }


def _answer(app: Any, text: str) -> None:
    (record,) = app.state.session_store.records.values()
    record.conversation_history.append(ChatMessage(role="assistant", content=text))


async def test_the_check_runs_while_the_review_runs_and_ends_with_its_verdict(
    monkeypatch: pytest.MonkeyPatch, github: list[tuple[str, str, dict[str, Any]]]
) -> None:
    app, _, run_id, _ = await _started(monkeypatch, _gate())
    method, path, body = github[0]
    assert (method, path) == ("POST", "/repos/acme/app/check-runs")
    assert body["status"] == "in_progress" and body["head_sha"] == "head111"
    assert body["name"] == "sandbox-review"

    (record,) = app.state.session_store.records.values()
    verdict = {
        "run": run_id,
        "conclusion": "success",
        "title": "Follows the guidelines",
        "summary": "All good.",
    }
    assert (
        await accept_output(app, "org1", record.session_id, {"github_check": verdict})
    ).startswith("Result received")
    _answer(app, "Reviewed.")
    assert await complete_run(app, "org1", run_id) == "delivered"
    method, path, body = github[-1]
    assert (method, path) == ("PATCH", "/repos/acme/app/check-runs/4242")
    assert (body["status"], body["conclusion"], body["output"]["title"]) == (
        "completed",
        "success",
        "Follows the guidelines",
    )


@pytest.mark.parametrize("ending", ["failed turn", "no verdict"])
async def test_a_review_that_ends_without_a_verdict_fails_its_check(
    monkeypatch: pytest.MonkeyPatch, github: list[tuple[str, str, dict[str, Any]]], ending: str
) -> None:
    app, _, run_id, _ = await _started(monkeypatch, _gate())
    if ending == "failed turn":
        _answer(app, f"{FAILED_ANSWER_PREFIX} The sandbox could not start.")
        assert await complete_run(app, "org1", run_id) == "failed"
    else:
        _answer(app, "I looked at it and it seems fine.")
        assert await complete_run(app, "org1", run_id) == "delivery_failed"
    method, path, body = github[-1]
    assert (method, path) == ("PATCH", "/repos/acme/app/check-runs/4242")
    assert body["conclusion"] == "failure" and body["status"] == "completed"
    assert "did not complete" in body["output"]["title"]
    run, _ = await RunStore(None).get("org1", run_id)  # type: ignore[misc]
    assert [d["kind"] for d in run.deliveries if d["status"] == "failed"] == (
        [] if ending == "failed turn" else ["github_check"]
    )


async def test_a_check_that_could_not_be_opened_is_still_reported_at_the_end(
    monkeypatch: pytest.MonkeyPatch, github: list[tuple[str, str, dict[str, Any]]]
) -> None:
    async def refused(_app: Any, _org: str, repository: str) -> GithubAccess:
        raise mission_delivery.DeliveryError(f"No installation covers {repository}.")

    monkeypatch.setattr(mission_delivery, "_github_access", refused)
    app, _, run_id, _ = await _started(monkeypatch, _gate())
    _, item = await RunStore(None).get("org1", run_id)  # type: ignore[misc]
    assert CHECK_KEY not in item and github == []

    async def access(_app: Any, _org: str, _repository: str) -> GithubAccess:
        return GithubAccess("ghs_app", "https://api.github.com", "the App")

    monkeypatch.setattr(mission_delivery, "_github_access", access)
    _answer(app, f"{FAILED_ANSWER_PREFIX} Crashed.")
    await complete_run(app, "org1", run_id)
    method, path, body = github[-1]
    assert (method, path) == ("POST", "/repos/acme/app/check-runs")
    assert (body["head_sha"], body["status"], body["conclusion"]) == (
        "head111",
        "completed",
        "failure",
    )


async def test_a_failed_pre_check_fails_the_check_whatever_the_agent_concludes(
    monkeypatch: pytest.MonkeyPatch, github: list[tuple[str, str, dict[str, Any]]]
) -> None:
    gate = _gate(pre_checks=(PreCheck("lint", "make lint"), PreCheck("rules", "./rules.sh")))
    app, _, run_id, _ = await _started(monkeypatch, gate)
    results = [
        {"name": "lint", "exit_code": 0, "output": "ok"},
        {"name": "rules", "exit_code": 2, "output": "secrets.env is committed"},
    ]
    await RunStore(None).note("org1", run_id, PRE_CHECKS_KEY, results)
    (record,) = app.state.session_store.records.values()
    success = {**_verdict(run_id)["github_check"], "summary": "x" * 20_000}
    await accept_output(app, "org1", record.session_id, {"github_check": success})
    _answer(app, "Reviewed.")
    await complete_run(app, "org1", run_id)
    body = github[-1][2]
    assert body["conclusion"] == "failure" and body["output"]["title"] == "Pre-checks failed"
    summary = body["output"]["summary"]
    assert summary.startswith("**Pre-checks failed**") and "**rules** exited with code 2" in summary
    assert "secrets.env is committed" in summary and "**lint**" not in summary
    assert len(summary) <= MAX_CHECK_SUMMARY_CHARS


# -- one pull request, several runs ------------------------------------------------------------


@pytest.mark.parametrize(
    "newer",
    [{"head_sha": "head222"}, {"base_branch": "release", "action": "base_changed"}],
    ids=["a push", "a new base"],
)
async def test_a_verdict_never_counts_for_a_run_that_replaced_it(
    monkeypatch: pytest.MonkeyPatch,
    github: list[tuple[str, str, dict[str, Any]]],
    newer: dict[str, Any],
) -> None:
    app, mission, first, _ = await _started(monkeypatch, _gate())
    second = await start_run(app, mission, _event(**newer))
    assert second.status == "resumed"
    # The first run's check fails before the second one opens: the last one reported counts.
    assert [(m, b["status"], b.get("conclusion")) for m, _, b in github] == [
        ("POST", "in_progress", None),
        ("PATCH", "completed", "failure"),
        ("POST", "in_progress", None),
    ]
    (record,) = app.state.session_store.records.values()
    refused = await accept_output(app, "org1", record.session_id, _verdict(first))
    assert refused.startswith("Rejected") and second.run_id not in refused
    _answer(app, "Reviewed the first commit.")
    assert await complete_run(app, "org1", second.run_id) == "delivery_failed"
    assert github[-1][2]["conclusion"] == "failure"
    run, _ = await RunStore(None).get("org1", first)  # type: ignore[misc]
    assert run.status == "failed" and "replaced" in str(run.error)


async def test_a_success_is_not_reported_once_the_base_is_another(
    monkeypatch: pytest.MonkeyPatch, github: list[tuple[str, str, dict[str, Any]]]
) -> None:
    app, _, run_id, _ = await _started(monkeypatch, _gate())
    (record,) = app.state.session_store.records.values()
    await accept_output(app, "org1", record.session_id, _verdict(run_id))
    _answer(app, "Reviewed.")
    BASE["now"] = "release"
    await complete_run(app, "org1", run_id)
    assert github[-1][2]["conclusion"] == "failure"
    assert "targets `release`" in github[-1][2]["output"]["summary"]


async def test_a_reviewed_commit_is_reviewed_again_on_reopening_or_another_base(
    monkeypatch: pytest.MonkeyPatch, github: list[tuple[str, str, dict[str, Any]]]
) -> None:
    app, mission, run_id, _ = await _started(monkeypatch, _gate())
    _answer(app, "No verdict.")
    await complete_run(app, "org1", run_id)
    assert (await start_run(app, mission, _event(action="labeled"))).status == "ignored"
    assert (await start_run(app, mission, _event(action="reopened"))).status == "resumed"
    # A draft retargeted without a run: the event that readies it carries the new base.
    ready = _event(action="ready_for_review", base_branch="release")
    assert (await start_run(app, mission, ready)).status == "resumed"

    advisory = _gate(deliveries=(Delivery("github_review"),))
    app, mission, _, _ = await _started(monkeypatch, advisory)
    assert (await start_run(app, mission, _event(action="reopened"))).status == "ignored"


def _pull_request_event(action: str, author: str, head: str, **extra: Any) -> TriggerEvent | None:
    payload = {
        "action": action,
        "repository": {"full_name": "acme/app"},
        "pull_request": {
            "number": 3,
            "author_association": "NONE",
            "user": {"type": author},
            "head": {"ref": "f", "sha": "h", "repo": {"full_name": head}},
            "base": {"ref": "main", "sha": "b"},
        },
        **extra,
    }
    return parse_github_trigger(json.dumps(payload).encode(), {"X-GitHub-Event": "pull_request"})


def test_only_a_gate_takes_a_new_base_or_a_bots_own_branch() -> None:
    gate, advisory = _gate(), _gate(deliveries=(Delivery("github_review"),))
    assert _pull_request_event("edited", "User", "acme/app") is None, "a new title is no event"
    based = _pull_request_event(
        "edited", "User", "acme/app", changes={"base": {"ref": {"from": "feat"}}}
    )
    assert based is not None
    delayed = replace(gate, triggers=(MissionTrigger("github_pr", delay_minutes=60),))
    assert event_for(gate, based) and event_for(advisory, based) is None
    assert trigger_delay(delayed.triggers, based) == 0

    bot = _pull_request_event("opened", "Bot", "acme/app")
    fork = _pull_request_event("opened", "Bot", "stranger/app")
    assert bot is not None and fork is not None
    taken = event_for(gate, bot)
    assert taken is not None and taken.trusted
    assert event_for(advisory, bot) is None and event_for(gate, fork) is None
    assert event_for(replace(gate, github_write=True), bot) is None


@pytest.mark.parametrize(
    "call",
    [
        {"method": "POST", "path": "/repos/acme/app/check-runs"},
        {"method": "PATCH", "path": "/repos/acme/app/check%2Druns/1"},
        {"method": "POST", "path": "/repos/acme/app/statuses/head111"},
        {"graphql": "mutation { createCheckRun(input: {}) { id } }", "repository": "acme/app"},
    ],
)
async def test_only_a_gates_own_session_is_refused_check_writes(
    monkeypatch: pytest.MonkeyPatch, call: dict[str, Any]
) -> None:
    sent: list[Any] = []

    async def reached(*args: Any, **_: Any) -> dict[str, Any]:
        sent.append(args)
        return {}

    monkeypatch.setattr(github_generic, "request", reached)
    monkeypatch.setattr(github_generic, "graphql", reached)

    async def as_session(mission: Mission) -> str:
        record = _new_session("s1", mission, _event(), "u1", "run1")

        async def write(_slug: str) -> GithubAccess:
            return await github_write_access(
                "acme/app",
                engine=None,
                db_mgr=None,
                org="org1",
                publishes_as_member=True,
                git_bundle=SimpleNamespace(user_token="t", source_details={}),  # type: ignore[arg-type]
                checks_refusal=checks_refusal_of(record.metadata),
            )

        return await github_generic.call(GithubAccess("t"), write, call)

    with pytest.raises(GithubError, match="Hand your verdict to `deliver`"):
        await as_session(_gate())
    assert sent == []
    await as_session(_gate(deliveries=(Delivery("github_review"),)))
    assert len(sent) == 1


async def test_pre_checks_without_a_base_do_not_run() -> None:
    driver = running(FakeSandboxDriver(), "s1")
    driver.script_command("command -v git", ExecResult(0, "", "", 1))
    driver.script_command("git clone", ExecResult(0, "BASE_SHA=\n", "", 1))
    results, _ = await run_pre_checks(driver, "s1", (PreCheck("paths", "./paths.sh"),), _event())
    assert results[0]["exit_code"] == -1 and "branched off" in results[0]["output"]
    assert not any("./paths.sh" in command for _, command in driver.exec_calls)


def _documented_pre_check() -> str:
    page = (Path(__file__).parents[2] / "doc/use/automation.md").read_text()
    body = next(b for b in re.findall(r"```json\n(.*?)```", page, re.S) if '"pre_checks"' in b)
    return str(json.loads(body)["pre_checks"][0]["command"])


@pytest.mark.parametrize(
    ("change", "passes"),
    [("app/new.txt", True), ("infra/new.tf", False), ("moved out", False), ("no base", False)],
)
def test_the_documented_pre_check_refuses_every_change_to_its_paths(
    tmp_path: Path, change: str, passes: bool
) -> None:
    def git(*args: str) -> str:
        command = ["git", "-c", "user.name=t", "-c", "user.email=t@t.invalid", *args]
        done = subprocess.run(command, cwd=tmp_path, check=True, capture_output=True, text=True)
        return done.stdout.strip()

    git("init", "-q")
    for folder in ("infra", "app"):
        (tmp_path / folder).mkdir()
        (tmp_path / folder / "kept.txt").write_text(f"{folder}\n" * 30)
    git("add", ".")
    git("-c", "commit.gpgsign=false", "commit", "-qm", "base")
    base = git("rev-parse", "HEAD")
    if change == "moved out":
        git("mv", "infra/kept.txt", "app/moved.txt")
    else:
        path = "app/new.txt" if change == "no base" else change
        (tmp_path / path).write_text("new\n")
        git("add", ".")
    git("-c", "commit.gpgsign=false", "commit", "-qm", "change")
    env = {**os.environ, "BASE_SHA": "" if change == "no base" else base, "HEAD_SHA": "HEAD"}
    done = subprocess.run(["sh", "-c", _documented_pre_check()], cwd=tmp_path, env=env, check=False)
    assert (done.returncode == 0) is passes


async def test_pre_checks_that_never_ran_fail_the_check(
    monkeypatch: pytest.MonkeyPatch, github: list[tuple[str, str, dict[str, Any]]]
) -> None:
    app, _, run_id, _ = await _started(monkeypatch, _gate(pre_checks=(PreCheck("lint", "true"),)))
    (record,) = app.state.session_store.records.values()
    await accept_output(app, "org1", record.session_id, _verdict(run_id))
    _answer(app, "Reviewed.")
    await complete_run(app, "org1", run_id)
    body = github[-1][2]
    assert body["conclusion"] == "failure" and "did not run" in body["output"]["summary"]


class _TimingOutDriver(FakeSandboxDriver):
    async def exec_command(
        self, session_id: str, command: str, *args: Any, **kw: Any
    ) -> ExecResult:
        if command == "./slow.sh":
            raise SandboxTimeoutError("Command timed out after 600 seconds", stdout="step 1\n")
        return await super().exec_command(session_id, command, *args, **kw)


async def test_pre_checks_run_on_the_head_with_their_commits_and_bounded_output() -> None:
    driver = running(_TimingOutDriver(), "s1")
    driver.script_command("git clone", ExecResult(0, "BASE_SHA=base000\n", "", 1))
    driver.script_command("command -v git", ExecResult(0, "", "", 1))
    flood = "\n".join(f"line {i} " + "y" * 200 for i in range(5000))
    driver.script_command("./rules.sh", ExecResult(3, flood, "", 1))
    driver.script_command("make lint", ExecResult(0, "clean\n", "", 1))
    checks = (
        PreCheck("lint", "make lint"),
        PreCheck("rules", "./rules.sh"),
        PreCheck("slow", "./slow.sh"),
    )

    results, base = await run_pre_checks(driver, "s1", checks, _event())

    assert base == "base000"
    assert [(r["name"], r["exit_code"]) for r in results] == [
        ("lint", 0),
        ("rules", 3),
        ("slow", -1),
    ]
    checkout = next(c for _, c in driver.exec_calls if "git clone" in c)
    assert "/tmp/majordome-pre-checks/app" in checkout and "head111" in checkout
    assert "git merge-base base000 head111" in checkout
    ran = [env for env in driver.exec_envs if env.get("HEAD_SHA")]
    assert ran and all(e["BASE_SHA"] == "base000" and e["HEAD_SHA"] == "head111" for e in ran)
    rules = results[1]["output"]
    assert len(rules) <= MAX_PRE_CHECK_OUTPUT_CHARS + 200, "one flood of output stays bounded"
    assert rules.startswith("line 0") and "line 4999" in rules
    assert "step 1" in results[2]["output"] and "timed out" in results[2]["output"]


async def test_a_pull_request_that_cannot_be_checked_out_fails_every_pre_check() -> None:
    driver = running(FakeSandboxDriver(), "s1")
    driver.script_command("command -v git", ExecResult(0, "", "", 1))
    driver.script_command("git clone", ExecResult(128, "", "fatal: reference is not a tree", 1))
    results, _ = await run_pre_checks(driver, "s1", (PreCheck("lint", "make lint"),), _event())
    assert results[0]["exit_code"] == -1 and "reference is not a tree" in results[0]["output"]
    assert not any("make lint" in c for _, c in driver.exec_calls)


async def test_the_agent_reads_the_pre_checks_before_its_first_step(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tests.turn_harness import run_turn

    driver = running(FakeSandboxDriver(), "s1")
    driver.script_command("command -v git", ExecResult(0, "", "", 1))
    driver.script_command("git clone", ExecResult(0, "BASE_SHA=base000\n", "", 1))
    driver.script_command("./rules.sh", ExecResult(1, "rule 4: no public bucket\n", "", 1))
    gate = _gate(
        id="mission_g",
        pre_checks=(PreCheck("rules", "./rules.sh"),),
        git_repos=("acme/rules",),
    )
    await RunStore(None).create(
        MissionRun(
            id="run_p",
            org_id="pre_checks_org",
            mission_id="mission_g",
            session_id="s",
            source="github_pr",
        ),
        {},
    )
    store = _Store()
    opened: list[set[tuple[str, str]]] = []
    create = store.create_session

    async def created(record: Any) -> None:
        opened.append(set(opened_repositories(record, {})))
        await create(record)

    monkeypatch.setattr(store, "create_session", created)
    app = SimpleNamespace(
        state=SimpleNamespace(db_manager=None, session_store=store, sandbox_driver=driver)
    )
    step = pre_check_step(
        app,
        replace(gate, org_id="pre_checks_org"),
        _event(),
        "run_p",
    )
    assert step is not None

    outcome = await run_turn(
        "pre_checks_org", prompt="Review it.", driver=driver, workspace_step=step
    )

    first = outcome.model.requests[0]
    opener = next(str(m.content) for m in first.messages if "Review it." in str(m.content))
    assert opener.index("Review it.") < opener.index("[Pre-checks]")
    assert "`rules` failed (exit 1)" in opener and "no public bucket" in opener
    _, item = await RunStore(None).get("pre_checks_org", "run_p")  # type: ignore[misc]
    assert item[PRE_CHECKS_KEY][0]["exit_code"] == 1
    ran_in = {session for session, command in driver.exec_calls if "./rules.sh" in command}
    assert ran_in == {"run_p_checks"}, "never the sandbox the agent reviews in"
    assert await driver.get_status("run_p_checks") == SandboxStatus.DESTROYED
    assert store.records == {}
    # A pre-check may clone what the mission lists, private repositories included.
    assert opened == [{("github", "acme/app"), ("github", "acme/rules")}]
    assert pre_check_step(SimpleNamespace(), gate, _event(source="api", number=0), "r") is None


# -- review options ----------------------------------------------------------------------------


def test_a_full_review_judges_the_whole_pull_request_every_time() -> None:
    gate = _gate(full_review=True, git_repos=("acme/sandbox-guidelines",))
    prompt = prompt_for(gate, _event(head_sha="new"), follow_up=False, reviewed_sha="old")
    assert "git diff origin/main...new" in prompt and "old..new" not in prompt
    assert "`acme/app` (branch `feat/page`), `acme/sandbox-guidelines`" in prompt
    judged = prompt_for(
        replace(gate, full_review=False),
        _event(head_sha="new"),
        follow_up=False,
        reviewed_sha="old",
    )
    assert "git diff origin/main...new" in judged, "a check never judges the last commits alone"
    incremental = prompt_for(
        replace(gate, full_review=False, deliveries=(Delivery("github_review"),)),
        _event(head_sha="new"),
        follow_up=False,
        reviewed_sha="old",
    )
    assert "git diff old..new" in incremental


def test_a_topic_filter_takes_only_repositories_tagged_with_one_of_its_topics() -> None:
    trigger = MissionTrigger(
        "github_pr", TriggerFilter(topics=("sandbox-internal", "sandbox-external"))
    )
    assert matches(trigger, _event(topics=("python", "Sandbox-External")))
    assert not matches(trigger, _event(topics=("python",)))
    assert not matches(trigger, _event())
    assert not matches(replace(trigger, source="gitlab_mr"), _event(source="gitlab_mr"))
    with pytest.raises(MissionError, match="GitHub trigger"):
        validate(_gate(triggers=(replace(trigger, source="gitlab_mr"),), deliveries=()))

    event = parse_github_trigger(
        b'{"action": "opened", "repository": {"full_name": "Acme/App", "topics": ["sandbox-internal"]},'
        b' "pull_request": {"number": 3, "author_association": "MEMBER",'
        b' "head": {"ref": "f", "sha": "h"}, "base": {"ref": "main", "sha": "b"}}}',
        {"X-GitHub-Event": "pull_request"},
    )
    assert event is not None and event.topics == ("sandbox-internal",) and event.base_sha == "b"
    assert matches(trigger, event)


@pytest.mark.parametrize(
    "changes, error",
    [
        ({"triggers": (MissionTrigger("gitlab_mr"),)}, "GitHub pull request trigger"),
        (
            {"deliveries": (Delivery("github_check", optional=True),)},
            "cannot be optional",
        ),
        ({"deliveries": (Delivery("github_check", check_name="bad\nname"),)}, "check's name"),
        ({"pre_checks": tuple(PreCheck(f"c{i}", "true") for i in range(6))}, "at most 5"),
        ({"pre_checks": (PreCheck("a", "true"), PreCheck("a", "false"))}, "name of its own"),
        ({"pre_checks": (PreCheck("a", " "),)}, "command of 1"),
    ],
)
def test_a_gate_mission_must_fit_what_it_reports(changes: dict[str, Any], error: str) -> None:
    with pytest.raises(MissionError, match=error):
        validate(_gate(**changes))


def test_the_api_keeps_a_gate_missions_check_review_pre_checks_and_topics() -> None:
    from api.main import app
    from fastapi.testclient import TestClient

    owner = {
        "X-Tenant-Org-Id": "gate_org",
        "X-Tenant-User-Id": "gate_owner",
        "X-User-Role": "admin",
    }
    body = {
        "name": "Sandbox review",
        "scope": "org",
        "mode": "review",
        "full_review": True,
        "triggers": [
            {"source": "github_pr", "filter": {"topics": ["Sandbox-Internal", "sandbox-external"]}}
        ],
        "git_repos": ["acme/sandbox-guidelines"],
        "pre_checks": [{"name": "paths", "command": "./paths.sh"}],
        "deliveries": [{"kind": "github_check", "check_name": "sandbox-review"}],
    }
    with TestClient(app) as client:
        app.state.db_manager = None
        app.state.mission_store = MissionStore(None)
        created = client.post("/v1/missions", json=body, headers=owner)
        assert created.status_code == 200, created.text
        (listed,) = client.get("/v1/missions", headers=owner).json()
        assert listed["full_review"] is True
        assert listed["triggers"][0]["filter"]["topics"] == ["sandbox-internal", "sandbox-external"]
        assert listed["pre_checks"] == [{"name": "paths", "command": "./paths.sh"}]
        check = next(d for d in listed["deliveries"] if d["kind"] == "github_check")
        assert check["check_name"] == "sandbox-review" and check["optional"] is False

        topic = {**body, "triggers": [{"source": "github_pr", "filter": {"topics": ["no spaces"]}}]}
        assert "not a GitHub topic" in client.post("/v1/missions", json=topic, headers=owner).text
        too_many = {**body, "pre_checks": [{"name": f"c{i}", "command": "true"} for i in range(6)]}
        assert client.post("/v1/missions", json=too_many, headers=owner).status_code == 422


def test_a_missions_session_starts_with_its_repositories_open_to_git() -> None:
    record = _new_session("s1", _gate(git_repos=("acme/rules",)), _event(), "u1", "run1")

    assert set(opened_repositories(record, {})) == {
        ("github", "acme/app"),
        ("github", "acme/rules"),
    }


async def test_a_follow_up_opens_the_repositories_before_it_pulls(
    monkeypatch: pytest.MonkeyPatch, github: list[Any]
) -> None:
    app, mission, _, spawned = await _started(monkeypatch, _gate(git_repos=("acme/rules",)))
    ((session_id, record),) = app.state.session_store.records.items()
    # As a session created before git was limited to opened repositories.
    del record.metadata[OPENED_REPOSITORIES_KEY]
    open_at_pull: list[set[tuple[str, str]]] = []

    class Driver(FakeSandboxDriver):
        async def exec_command(self, *args: Any, **kwargs: Any) -> Any:
            if "git fetch" in str(args):
                open_at_pull.append(set(opened_repositories(record, {})))
            return await super().exec_command(*args, **kwargs)

    app.state.sandbox_driver = driver = Driver()
    driver.script_command("rev-parse", ExecResult(0, "/workspace/app\n", "", 0))
    await driver.start_sandbox(session_id)
    record.metadata["active_repository"] = "/workspace/app"

    outcome = await start_run(app, mission, _event(head_sha="head222"))
    assert outcome.status == "resumed" and open_at_pull == [], "it syncs inside the turn"

    async def ensure(_session_id: str) -> None: ...

    await spawned[-1]["workspace_step"](driver, ensure, session_id)

    assert open_at_pull == [{("github", "acme/app"), ("github", "acme/rules")}]


def test_a_new_run_takes_the_missions_agent_and_mode_as_they_are_now() -> None:
    mission = _gate(agent_id="old", permission_mode="plan")
    record = _new_session("s1", mission, _event(), "u1", "run1")

    _for_this_run(replace(mission, agent_id="new", permission_mode="auto"), _event(), "run2")(
        record
    )

    assert record.metadata["agent_id"] == "new"
    assert record.metadata["permission_mode"] == "auto"
